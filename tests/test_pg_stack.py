"""技术约定核对：数据库是 PostgreSQL 16，业务表带统一审计列。

这两条是「放在 README 里的承诺」，所以用用例钉住，而不是靠人记得。
"""
from __future__ import annotations

from sqlalchemy import text

from app.db import get_engine
from app.models import (
    CrmContact,
    CrmRequirement,
    CrmRequestLog,
    CrmTask,
    CrmVisit,
    SaiMinutesPreview,
    SaiMinutesTask,
    SaiReviewApproval,
    SaiVisit,
    SaiWritebackLog,
    SaiWritebackRun,
)

AUDIT_COLUMNS = {"id", "org_id", "site_id", "created_at", "created_by", "updated_at", "deleted_at"}

BUSINESS_TABLES = [
    SaiVisit,
    SaiMinutesTask,
    SaiMinutesPreview,
    SaiReviewApproval,
    SaiWritebackRun,
    SaiWritebackLog,
    CrmVisit,
    CrmRequirement,
    CrmTask,
    CrmContact,
    CrmRequestLog,
]


def test_engine_is_postgresql_16(client):
    engine = get_engine()
    assert engine.dialect.name == "postgresql"
    with engine.connect() as conn:
        version = conn.execute(text("show server_version")).scalar_one()
    major = int(str(version).split(".")[0])
    assert major == 16, f"期望 PostgreSQL 16，实际 {version}"


def test_jsonb_is_used_for_snapshots(client):
    """预览条目/日志快照用 JSONB，不是 text —— 便于以后按条目检索。"""
    with get_engine().connect() as conn:
        types = dict(
            conn.execute(
                text(
                    "select table_name || '.' || column_name, data_type from information_schema.columns "
                    "where table_schema = 'public' and data_type in ('jsonb', 'json')"
                )
            ).all()
        )
    assert types.get("sai_minutes_previews.items") == "jsonb"
    assert types.get("sai_writeback_logs.before") == "jsonb"
    assert types.get("sai_writeback_runs.response") == "jsonb"


def test_every_business_table_carries_audit_columns(client):
    with get_engine().connect() as conn:
        rows = conn.execute(
            text(
                "select table_name, column_name from information_schema.columns "
                "where table_schema = 'public' and table_name = any(:tables)"
            ),
            {"tables": [model.__tablename__ for model in BUSINESS_TABLES]},
        ).all()
    present: dict[str, set[str]] = {}
    for table, column in rows:
        present.setdefault(table, set()).add(column)
    for model in BUSINESS_TABLES:
        missing = AUDIT_COLUMNS - present.get(model.__tablename__, set())
        assert not missing, f"{model.__tablename__} 缺统一审计列：{sorted(missing)}"
