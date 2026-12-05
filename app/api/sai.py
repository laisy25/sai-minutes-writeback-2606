"""纪要写回 / 重试 / 撤销 / 复核确认的 HTTP 入口。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.errors import NotFound
from app.models import SaiMinutesPreview, SaiMinutesTask, SaiWritebackLog, SaiWritebackRun
from app.schemas import ConfirmRequest, RetryRequest, UndoRequest, WritebackRequest
from app.services import review, undo, writeback

router = APIRouter(prefix="/api/sai", tags=["sai"])


def actor_from(request: Request, fallback: str | None = None) -> str:
    """操作人来自网关注入的请求头；本地演示给个默认值。"""
    return request.headers.get("X-Actor-Id") or fallback or "sales-001"


@router.post("/visits/{visit_id}/minutes/{task_id}/writeback")
def writeback_minutes(
    visit_id: str,
    task_id: str,
    body: WritebackRequest,
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    """按预览逐项写回 CRM。同一 preview_id 重复提交返回首次结果。"""
    payload, replayed = writeback.execute_writeback(
        db,
        visit_id=visit_id,
        task_id=task_id,
        preview_id=body.preview_id,
        excluded_items=body.excluded_items,
        actor=actor_from(request),
    )
    if replayed:
        response.headers["X-Idempotent-Replay"] = "true"
    return payload


@router.post("/visits/{visit_id}/minutes/{task_id}/writeback/retry")
def retry_writeback(
    visit_id: str,
    task_id: str,
    body: RetryRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """失败项单独重试：只重试点名的条目，不碰已成功的。"""
    return writeback.retry_failed_items(
        db,
        visit_id=visit_id,
        task_id=task_id,
        preview_id=body.preview_id,
        item_keys=body.item_keys,
        actor=body.actor_id or actor_from(request),
    )


@router.post("/visits/{visit_id}/minutes/{task_id}/writeback/undo")
def undo_writeback(
    visit_id: str,
    task_id: str,
    body: UndoRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    """24 小时内撤销：更新回退旧值、新建对象软删除，被别人改过的项跳过。"""
    return undo.undo_writeback(
        db,
        visit_id=visit_id,
        task_id=task_id,
        preview_id=body.preview_id,
        actor=body.actor_id or actor_from(request),
        reason=body.reason,
    )


@router.get("/visits/{visit_id}/minutes/{task_id}/writeback/logs")
def writeback_logs(
    visit_id: str,
    task_id: str,
    preview_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """逐项日志：撤销与审计都以它为准。"""
    task = db.get(SaiMinutesTask, task_id)
    if task is None or task.visit_id != visit_id:
        raise NotFound("纪要任务不存在", detail={"task_id": task_id})

    stmt = select(SaiWritebackLog).where(SaiWritebackLog.task_id == task_id)
    if preview_id:
        stmt = stmt.where(SaiWritebackLog.preview_id == preview_id)
    rows = list(db.scalars(stmt.order_by(SaiWritebackLog.item_index, SaiWritebackLog.attempt)))
    run = None
    if preview_id:
        run = db.scalar(select(SaiWritebackRun).where(SaiWritebackRun.preview_id == preview_id))
    return {
        "task_id": task_id,
        "task_status": task.status,
        "preview_id": preview_id,
        "run_status": run.status if run else None,
        "items": [
            {
                "item_key": row.item_key,
                "item_index": row.item_index,
                "operation": row.operation,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "status": row.status,
                "attempt": row.attempt,
                "error_code": row.error_code,
                "error_message": row.error_message,
                "before": row.before,
                "after": row.after,
                "undone": row.undone,
                "undo_outcome": row.undo_outcome,
                "undo_note": row.undo_note,
            }
            for row in rows
        ],
    }


@router.post("/previews/{preview_id}/confirm")
def confirm_preview(preview_id: str, body: ConfirmRequest, request: Request, db: Session = Depends(get_db)):
    """复核队列审批接口（桩）：L1 业务员本人确认，L2 主管审批。

    前端「确认并写回」先调这里，再调 writeback —— 这样复核队列里留下本人确认的痕迹，
    而不是靠写回接口自己相信自己。
    """
    preview = db.get(SaiMinutesPreview, preview_id)
    if preview is None or preview.deleted_at is not None:
        raise NotFound("预览不存在", detail={"preview_id": preview_id})
    row = review.confirm_preview(
        db,
        preview,
        approver_id=body.approver_id or actor_from(request),
        level=body.level,
        note=body.note,
    )
    return {
        "preview_id": preview_id,
        "task_id": row.task_id,
        "level": row.level,
        "status": row.status,
        "approver_id": row.approver_id,
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
    }
