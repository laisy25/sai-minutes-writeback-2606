"""测试夹具：每个用例一套干净库，时钟可推，CRM 故障可注入。"""
from __future__ import annotations

import os
import tempfile

_TMP = tempfile.mkdtemp(prefix="sai-2606-").replace("\\", "/")
os.environ["SAI_DATABASE_URL"] = f"sqlite:///{_TMP}/sai.db"
os.environ.pop("SAI_CRM_BASE_URL", None)
os.environ["SAI_CRM_BATCH_ENABLED"] = "1"
os.environ["SAI_UNDO_WINDOW_HOURS"] = "24"

import pytest  # noqa: E402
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
    dsn = os.environ.get("SAI_TEST_PG_DSN", "")
    if not dsn:
        pytest.skip("未提供 SAI_TEST_PG_DSN，跳过真实 PostgreSQL 迁移验证")
    return dsn
