"""CRM 写接口桩的 HTTP 路由（S2-CRM 替身）。

真接 CRM 时把 SAI_CRM_BASE_URL 指过去即可，写回侧一行不用改。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import BusinessError, NotFound
from app.schemas import CrmBatchRequest, CrmSingleRequest, FaultRequest
from app.services import crm_stub

router = APIRouter(prefix="/api/crm", tags=["crm-stub"])


def _single(db: Session, *, operation: str, target_id: str | None, body: CrmSingleRequest, path: str) -> dict:
    item = {
        "item_key": body.item_key,
        "operation": operation,
        "target_id": target_id,
        "payload": body.payload,
        "dedupe_key": body.idempotency_key,
        "actor_id": body.actor_id,
        "org_id": body.org_id,
        "site_id": body.site_id,
    }
    try:
        out = crm_stub.handle_single(db, item, path=path)
    except crm_stub.CrmItemError as exc:
        raise BusinessError(exc.message, detail=exc.as_dict(), status_code=exc.status_code) from exc
    result = out["results"][0]
    if not result.get("ok"):
        error = result.get("error") or {}
        # 目标对象不存在是 404，其余是字段校验类 422
        if error.get("code") == "CRM_TARGET_NOT_FOUND":
            raise NotFound(error.get("message", "对象不存在"), detail=error)
        raise BusinessError(error.get("message", "CRM 写失败"), detail=error, status_code=422)
    return result["data"]


@router.post("/batch")
def batch_write(body: CrmBatchRequest, db: Session = Depends(get_db)):
    """批量事务接口：一次收整组，逐项 SAVEPOINT，成功项不回滚。"""
    return crm_stub.handle_batch(db, [item.model_dump() for item in body.items])


@router.post("/visits")
def create_visit(body: CrmSingleRequest, db: Session = Depends(get_db)):
    return _single(db, operation="create_visit", target_id=None, body=body, path="/api/crm/visits")


@router.patch("/requirements/{target_id}")
def update_requirement(target_id: str, body: CrmSingleRequest, db: Session = Depends(get_db)):
    return _single(db, operation="update_requirement", target_id=target_id, body=body,
                   path=f"/api/crm/requirements/{target_id}")


@router.post("/tasks")
def create_task(body: CrmSingleRequest, db: Session = Depends(get_db)):
    return _single(db, operation="create_task", target_id=None, body=body, path="/api/crm/tasks")


@router.patch("/contacts/{target_id}")
def update_contact(target_id: str, body: CrmSingleRequest, db: Session = Depends(get_db)):
    return _single(db, operation="update_contact_role", target_id=target_id, body=body,
                   path=f"/api/crm/contacts/{target_id}")


@router.post("/_control/faults")
def inject_fault(body: FaultRequest):
    """让指定 item_key 的写操作失败，用来演示「第 3 项失败」。"""
    crm_stub.set_fault(body.item_key, body.code, body.message)
    return {"faults": crm_stub.FAULTS}


@router.delete("/_control/faults")
def clear_faults():
    crm_stub.clear_faults()
    return {"faults": {}}


@router.get("/_control/faults")
def list_faults():
    return {"faults": crm_stub.FAULTS}


@router.get("/_control/requests")
def list_requests(limit: int = 50, db: Session = Depends(get_db)):
    """桩侧收单记录：幂等验收时用它数「CRM 到底收到几组请求」。"""
    from sqlalchemy import select

    from app.models import CrmRequestLog

    rows = list(
        db.scalars(select(CrmRequestLog).order_by(CrmRequestLog.created_at.desc()).limit(limit))
    )
    items = [
        {
            "kind": row.kind,
            "item_count": row.item_count,
            "ok_count": row.ok_count,
            "failed_count": row.failed_count,
            "item_keys": row.item_keys,
            "http_path": row.http_path,
        }
        for row in rows
    ]
    return {"count": len(items), "requests": items}


@router.get("/requirements/{target_id}")
def read_requirement(target_id: str, db: Session = Depends(get_db)):
    from app.models import CrmRequirement

    row = db.get(CrmRequirement, target_id)
    if row is None or row.deleted_at is not None:
        raise NotFound("需求不存在", detail={"requirement_id": target_id})
    return {
        "id": row.id,
        "enterprise_name": row.enterprise_name,
        "demand_tags": row.demand_tags,
        "budget_cents": row.budget_cents,
        "stage": row.stage,
        "version": row.version,
        "updated_by": row.updated_by,
    }
