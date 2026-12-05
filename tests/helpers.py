"""用例用的小工具：HTTP 调用、日志读取、直接取库里的行。"""
from __future__ import annotations

from app.services.demo_data import seed_scenario  # noqa: F401  (用例统一从这里拿数据)


def confirm(client, preview_id: str, approver: str = "sales-001", level: str = "L1"):
    return client.post(
        f"/api/sai/previews/{preview_id}/confirm",
        json={"approver_id": approver, "level": level},
    )


def writeback(client, ids: dict, excluded: list | None = None, headers: dict | None = None):
    return client.post(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback",
        json={"preview_id": ids["preview_id"], "excluded_items": excluded or []},
        headers=headers or {},
    )


def retry(client, ids: dict, item_keys: list):
    return client.post(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback/retry",
        json={"preview_id": ids["preview_id"], "item_keys": item_keys},
    )


def undo(client, ids: dict, reason: str = "业务员撤回"):
    return client.post(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback/undo",
        json={"preview_id": ids["preview_id"], "reason": reason},
    )


def logs(client, ids: dict) -> dict:
    resp = client.get(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback/logs",
        params={"preview_id": ids["preview_id"]},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def crm_request_logs() -> list:
    from sqlalchemy import select

    from app.db import get_session_factory
    from app.models import CrmRequestLog

    session = get_session_factory()()
    try:
        return list(session.scalars(select(CrmRequestLog).order_by(CrmRequestLog.created_at)))
    finally:
        session.close()


def crm_tasks() -> list:
    from sqlalchemy import select

    from app.db import get_session_factory
    from app.models import CrmTask

    session = get_session_factory()()
    try:
        return list(session.scalars(select(CrmTask)))
    finally:
        session.close()


def row(model, pk: str):
    from app.db import get_session_factory

    session = get_session_factory()()
    try:
        return session.get(model, pk)
    finally:
        session.close()
