"""在真实 PostgreSQL 16 上跑迁移：upgrade head / 索引与唯一约束 / downgrade base。

用独立的库（SAI_TEST_PG_DSN），与行为用例的库分开：
迁移用例会 downgrade base，不能在行为库上跑。
"""
from __future__ import annotations

import os

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

EXPECTED_TABLES = {
    "sai_visits",
    "sai_minutes_tasks",
    "sai_minutes_previews",
    "sai_review_approvals",
    "sai_writeback_runs",
    "sai_writeback_logs",
    "crm_visits",
    "crm_requirements",
    "crm_tasks",
    "crm_contacts",
    "crm_request_logs",
}


def _config(dsn: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", dsn)
    os.environ["SAI_ALEMBIC_URL"] = dsn
    return cfg


def test_upgrade_head_creates_tables_and_unique_index(pg_dsn):
    cfg = _config(pg_dsn)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    engine = create_engine(pg_dsn)
    inspector = inspect(engine)
    try:
        tables = set(inspector.get_table_names())
        assert EXPECTED_TABLES <= tables

        runs_indexes = inspector.get_indexes("sai_writeback_runs")
        preview_unique = [
            index for index in runs_indexes
            if index["unique"] and index["column_names"] == ["preview_id"]
        ]
        assert preview_unique, f"preview_id 上没有唯一索引：{runs_indexes}"

        task_indexes = inspector.get_indexes("crm_tasks")
        assert any(i["unique"] and i["column_names"] == ["dedupe_key"] for i in task_indexes)

        columns = {c["name"] for c in inspector.get_columns("sai_writeback_logs")}
        assert {"before", "after", "attempt", "undo_outcome", "undo_note"} <= columns

        with engine.connect() as conn:
            version = conn.execute(text("select version()")).scalar()
            assert "PostgreSQL" in version
    finally:
        engine.dispose()


def test_duplicate_preview_id_is_rejected_by_the_database(pg_dsn):
    cfg = _config(pg_dsn)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")

    engine = create_engine(pg_dsn)
    insert = text(
        "insert into sai_writeback_runs (id, org_id, site_id, created_at, created_by, updated_at, "
        "preview_id, task_id, visit_id, status, attempts, total_items, succeeded_items, failed_items, "
        "excluded_items, batch_mode, started_at) values "
        "(:id, 'org-demo', 'site-demo', now(), 'sales-001', now(), "
        "'preview-dup', 'task-1', 'visit-1', 'written_back', 1, 5, 5, 0, 0, 'batch', now())"
    )
    try:
        with engine.begin() as conn:
            conn.execute(insert, {"id": "run-1"})
        with pytest.raises(Exception) as excinfo:
            with engine.begin() as conn:
                conn.execute(insert, {"id": "run-2"})
        assert "unique" in str(excinfo.value).lower() or "duplicate" in str(excinfo.value).lower()
    finally:
        engine.dispose()


def test_downgrade_base_removes_everything(pg_dsn):
    cfg = _config(pg_dsn)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")

    engine = create_engine(pg_dsn)
    try:
        remaining = set(inspect(engine).get_table_names()) & EXPECTED_TABLES
        assert remaining == set(), remaining
    finally:
        engine.dispose()
