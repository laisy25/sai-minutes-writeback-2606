"""CRM 写接口桩（S2-CRM 的替身）。

桩就是一个真实的 HTTP API：/api/crm/visits、/api/crm/requirements/{id}、
/api/crm/tasks、/api/crm/contacts/{id}，另有批量入口 /api/crm/batch。
同一份实现既被 HTTP 路由调用，也被进程内传输调用，行为完全一致。

两点刻意设计：
1. 每次收单都写 crm_request_logs —— 「同一 preview_id 提交两次，CRM 只收到一组请求」
   是桩侧的自证，不依赖调用方计数器。
2. 批量入口逐项开 SAVEPOINT 并各自落库：某一项失败只回滚该项，
   已成功项不回滚，正好对上本单「部分写回」的口径。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.errors import BusinessError
from app.models import CrmContact, CrmRequirement, CrmRequestLog, CrmTask, CrmVisit, new_id

# 演示/测试用的故障注入：item_key -> {code, message}
FAULTS: dict[str, dict[str, str]] = {}

UPDATABLE_REQUIREMENT_FIELDS = ("demand_tags", "budget_cents", "stage")
UPDATABLE_CONTACT_FIELDS = ("role", "title")


class CrmItemError(Exception):
    """单项写失败。带机器可读 code，写回日志里原样记录。"""

    def __init__(self, code: str, message: str, *, status_code: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


def set_fault(item_key: str, code: str = "CRM_VALIDATION_FAILED", message: str = "字段校验失败") -> None:
    FAULTS[item_key] = {"code": code, "message": message}


def clear_faults() -> None:
    FAULTS.clear()


def _active(model, session: Session, obj_id: str):
    row = session.get(model, obj_id)
    if row is None or row.deleted_at is not None:
        raise CrmItemError("CRM_TARGET_NOT_FOUND", f"{model.__tablename__} 不存在或已删除", status_code=404)
    return row


def _touch(row, actor: str) -> None:
    row.version = (row.version or 1) + 1
    row.updated_by = actor
    row.updated_at = clock.now()


def apply_item(session: Session, item: dict) -> dict:
    """执行一次 CRM 写。成功返回 {code: ..., data: {...}}，失败抛 CrmItemError。"""
    item_key = item.get("item_key") or "item"
    fault = FAULTS.get(item_key)
    if fault:
        raise CrmItemError(fault["code"], fault["message"])

    operation = item["operation"]
    payload: dict = item.get("payload") or {}
    actor = item.get("actor_id") or "system"
    now = clock.now()

    if operation == "create_visit":
        row = CrmVisit(
            id=new_id(),
            org_id=item.get("org_id") or "org-demo",
            site_id=item.get("site_id") or "site-demo",
            created_by=actor,
            enterprise_name=payload["enterprise_name"],
            owner_id=payload["owner_id"],
            visited_at=payload.get("visited_at"),
            summary=payload.get("summary"),
        )
        session.add(row)
        session.flush()
        return {"id": row.id, "version": row.version, "operation": operation}

    if operation == "update_requirement":
        row = _active(CrmRequirement, session, item["target_id"])
        for field in UPDATABLE_REQUIREMENT_FIELDS:
            if field in payload:
                setattr(row, field, payload[field])
        _touch(row, actor)
        session.flush()
        return {
            "id": row.id,
            "version": row.version,
            "operation": operation,
            "fields": {f: getattr(row, f) for f in UPDATABLE_REQUIREMENT_FIELDS},
        }

    if operation == "create_task":
        dedupe_key = item.get("dedupe_key") or f"{item_key}:{now.timestamp()}"
        existing = session.scalar(select(CrmTask).where(CrmTask.dedupe_key == dedupe_key))
        if existing is not None:
            # 幂等兜底：同一去重键不建第二条待办
            return {"id": existing.id, "version": existing.version, "operation": operation, "deduped": True}
        row = CrmTask(
            id=new_id(),
            org_id=item.get("org_id") or "org-demo",
            site_id=item.get("site_id") or "site-demo",
            created_by=actor,
            title=payload["title"],
            owner_id=payload["owner_id"],
            due_at=payload.get("due_at"),
            dedupe_key=dedupe_key,
        )
        session.add(row)
        session.flush()
        return {"id": row.id, "version": row.version, "operation": operation, "deduped": False}

    if operation == "update_contact_role":
        row = _active(CrmContact, session, item["target_id"])
        for field in UPDATABLE_CONTACT_FIELDS:
            if field in payload:
                setattr(row, field, payload[field])
        _touch(row, actor)
        session.flush()
        return {
            "id": row.id,
            "version": row.version,
            "operation": operation,
            "fields": {f: getattr(row, f) for f in UPDATABLE_CONTACT_FIELDS},
        }

    raise CrmItemError("CRM_UNKNOWN_OPERATION", f"未知写操作 {operation}")


def _log_request(session: Session, *, kind: str, items: list[dict], ok: int, failed: int, path: str) -> None:
    session.add(
        CrmRequestLog(
            kind=kind,
            item_count=len(items),
            ok_count=ok,
            failed_count=failed,
            item_keys=[i.get("item_key") for i in items],
            http_path=path,
        )
    )


def handle_batch(session: Session, items: list[dict], *, path: str = "/api/crm/batch") -> dict:
    """一个请求处理整组写操作；逐项 SAVEPOINT，成功项不回滚。"""
    results: list[dict] = []
    ok = 0
    failed = 0
    for item in items:
        try:
            with session.begin_nested():
                data = apply_item(session, item)
            ok += 1
            results.append({"item_key": item.get("item_key"), "ok": True, "data": data})
        except CrmItemError as exc:
            failed += 1
            results.append({"item_key": item.get("item_key"), "ok": False, "error": exc.as_dict()})
    _log_request(session, kind="batch", items=items, ok=ok, failed=failed, path=path)
    session.commit()
    return {"mode": "batch", "results": results, "ok_count": ok, "failed_count": failed}


def handle_single(session: Session, item: dict, *, path: str) -> dict:
    """逐项提交路径：一个请求写一项。"""
    try:
        with session.begin_nested():
            data = apply_item(session, item)
        result = {"item_key": item.get("item_key"), "ok": True, "data": data}
        ok, failed = 1, 0
    except CrmItemError as exc:
        result = {"item_key": item.get("item_key"), "ok": False, "error": exc.as_dict()}
        ok, failed = 0, 1
    _log_request(session, kind="single", items=[item], ok=ok, failed=failed, path=path)
    session.commit()
    return {"mode": "single", "results": [result], "ok_count": ok, "failed_count": failed}


def raise_as_business(exc: CrmItemError) -> BusinessError:
    return BusinessError(exc.message, detail=exc.as_dict(), status_code=502)
