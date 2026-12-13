"""测试夹具：每个用例一套干净库（PostgreSQL 16），时钟可推，CRM 故障可注入。

本单统一使用 PostgreSQL 16，测试不再跑在 SQLite 上：

    export SAI_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai_test   # 行为用例
    export SAI_TEST_PG_DSN=postgresql+psycopg://postgres@127.0.0.1:5432/sai_migrate      # 迁移用例

两个库必须分开：迁移用例会 downgrade base，行为用例则 drop_all/create_all。
没配就直接报错而不是静默跳过 —— 跳过会让「本机真跑过 PostgreSQL」变成一句空话。
"""
from __future__ import annotations

import os

import pytest

_BEHAVIOR_DSN = (os.environ.get("SAI_TEST_DATABASE_URL") or os.environ.get("SAI_DATABASE_URL") or "").strip()
_PG_DSN = (os.environ.get("SAI_TEST_PG_DSN") or "").strip()


def _require(dsn: str, name: str) -> None:
    if not dsn:
        raise RuntimeError(
            f"缺少 {name}：本单统一 PostgreSQL 16，请先起一个 16 实例并导出 DSN，例如 "
            "postgresql+psycopg://postgres@127.0.0.1:5432/sai_test（见 README「跑起来」）。"
        )
    if not dsn.startswith("postgresql"):
        raise RuntimeError(f"{name} 必须是 PostgreSQL 连接串，当前是 {dsn!r}")


_require(_BEHAVIOR_DSN, "SAI_TEST_DATABASE_URL")
_require(_PG_DSN, "SAI_TEST_PG_DSN")
if _BEHAVIOR_DSN == _PG_DSN:
    raise RuntimeError("SAI_TEST_DATABASE_URL 与 SAI_TEST_PG_DSN 必须是两个不同的库")

os.environ["SAI_DATABASE_URL"] = _BEHAVIOR_DSN
os.environ.pop("SAI_CRM_BASE_URL", None)
os.environ["SAI_CRM_BATCH_ENABLED"] = "1"
os.environ["SAI_UNDO_WINDOW_HOURS"] = "24"

from fastapi.testclient import TestClient  # noqa: E402

from app.services.demo_data import seed_scenario  # noqa: E402,F401  (用例从这里 import)


@pytest.fixture()
def client():
    from app import clock
    from app.db import create_all, drop_all
    from app.main import app
    from app.services import crm_stub

    drop_all()
    create_all()
    crm_stub.clear_faults()
    clock.reset()
    os.environ["SAI_CRM_BATCH_ENABLED"] = "1"
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def pg_dsn() -> str:
    return _PG_DSN
