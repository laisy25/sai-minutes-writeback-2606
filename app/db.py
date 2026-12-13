"""数据库连接与会话。

本单统一使用 PostgreSQL 16（技术约定里指定的唯一数据库）：
- 连接串只从环境变量 `SAI_DATABASE_URL` 读，代码里不写死任何地址或口令；
- 引擎带 pool_pre_ping，避免长连接被中间网关掐断后第一次查询失败；
- 生产用 `alembic upgrade head` 建表，演示/测试用 `create_all()`。
"""
from __future__ import annotations

from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.models import Base

_engine: Engine | None = None
_session_factory: sessionmaker[Session] | None = None


def _build_engine() -> Engine:
    settings = get_settings()
    url = settings.database_url
    if not url:
        raise RuntimeError(
            "缺少 SAI_DATABASE_URL：本单统一 PostgreSQL 16，请设置连接串，"
            "例如 postgresql+psycopg://postgres@127.0.0.1:5432/sai"
        )
    if not url.startswith("postgresql"):
        raise RuntimeError(
            f"本单只支持 PostgreSQL 16，SAI_DATABASE_URL 是 {url!r}；"
            "示例：postgresql+psycopg://postgres@127.0.0.1:5432/sai"
        )
    return create_engine(url, future=True, pool_pre_ping=True)


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = _build_engine()
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _session_factory
    if _session_factory is None:
        _session_factory = sessionmaker(bind=get_engine(), expire_on_commit=False, future=True)
    return _session_factory


def session_scope() -> Session:
    return get_session_factory()()


def get_db() -> Iterator[Session]:
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


def create_all() -> None:
    Base.metadata.create_all(bind=get_engine())


def drop_all() -> None:
    Base.metadata.drop_all(bind=get_engine())


def reset_engine() -> None:
    """测试换库用：丢掉缓存，下次重新按环境变量建连接。"""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None
