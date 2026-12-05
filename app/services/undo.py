"""24 小时撤销。

照 sai_writeback_logs 反向执行：
- 本次新建的对象（拜访、待办）→ 软删除；
- 本次改过的字段（需求、联系人角色）→ 恢复 before 快照；
- 其间被别人改过的对象 → 跳过并在响应里点名，不覆盖别人的改动；
- 超过 24 小时 → 409 UNDO_WINDOW_EXPIRED。
"""
from __future__ import annotations

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.config import get_settings
from app.errors import AlreadyUndone, BusinessError, NothingToUndo, UndoWindowExpired
from app.models import (
    CrmContact,
    CrmRequirement,
    CrmTask,
    CrmVisit,
    SaiWritebackRun,
)
from app.services.preview import get_task
from app.services.writeback import latest_logs, target_type

MODEL_BY_OPERATION = {
    "create_visit": CrmVisit,
    "update_requirement": CrmRequirement,
    "create_task": CrmTask,
    "update_contact_role": CrmContact,
}

RESTORABLE_FIELDS = {
    "update_requirement": ("demand_tags", "budget_cents", "stage"),
    "update_contact_role": ("role", "title"),
}


def _find_run(session: Session, task_id: str, preview_id: str | None) -> SaiWritebackRun | None:
    stmt = select(SaiWritebackRun).where(SaiWritebackRun.task_id == task_id)
    if preview_id:
        stmt = stmt.where(SaiWritebackRun.preview_id == preview_id)
    stmt = stmt.order_by(SaiWritebackRun.completed_at.desc())
    return session.scalar(stmt)


def undo_writeback(
    session: Session,
    *,
    visit_id: str,
    task_id: str,
    preview_id: str | None,
    actor: str,
    reason: str | None = None,
) -> dict:
    settings = get_settings()
    task = get_task(session, visit_id, task_id)
    run = _find_run(session, task.id, preview_id)

    if run is None:
        raise NothingToUndo("该任务还没有写回记录", detail={"task_id": task_id})
    if run.status in {"undone", "undone_with_conflicts"}:
        raise AlreadyUndone(
            "这次写回已经撤销过", detail={"preview_id": run.preview_id, "status": run.status}
        )
    if run.status not in {"written_back", "partially_written"}:
        raise NothingToUndo(
            "当前状态不可撤销（还没写回完成）", detail={"preview_id": run.preview_id, "status": run.status}
        )

    completed = clock.as_aware(run.completed_at)
    deadline = completed + timedelta(hours=settings.undo_window_hours)
    now = clock.now()
    if now > deadline:
        raise UndoWindowExpired(
            f"已超过 {settings.undo_window_hours} 小时撤销窗口",
            detail={
                "preview_id": run.preview_id,
                "completed_at": clock.iso(completed),
                "undo_deadline": clock.iso(deadline),
                "now": clock.iso(now),
                "undo_window_hours": settings.undo_window_hours,
            },
        )

    _, latest = latest_logs(session, run.id)
    reverted: list[dict] = []
    skipped: list[dict] = []

    for log in sorted(latest.values(), key=lambda row: row.item_index):
        if log.status != "succeeded" or log.undone:
            continue
        model = MODEL_BY_OPERATION.get(log.operation)
        row = session.get(model, log.target_id) if model and log.target_id else None

        if model is None or row is None:
            _mark_skipped(log, "对象已不存在", now)
            skipped.append({"item_key": log.item_key, "target_id": log.target_id, "reason": "对象已不存在"})
            continue

        if log.operation.startswith("create_"):
            if row.deleted_at is not None:
                _mark_skipped(log, "对象已被删除", now)
                skipped.append({"item_key": log.item_key, "target_id": log.target_id, "reason": "对象已被删除"})
                continue
            row.deleted_at = now
            row.updated_at = now
            row.updated_by = actor
            log.undo_outcome = "reverted"
            log.undo_note = "已软删除本次新建对象"
            log.undone = True
            log.undone_at = now
            reverted.append(
                {
                    "item_key": log.item_key,
                    "operation": log.operation,
                    "target_type": target_type(log.operation),
                    "target_id": log.target_id,
                    "action": "soft_deleted",
                }
            )
            continue

        # update 类：先看有没有被别人改过（版本号是最省事的乐观锁）
        expected_version = (log.after or {}).get("version")
        if expected_version is not None and row.version != expected_version:
            note = f"已被他人修改：version {expected_version}→{row.version}（{row.updated_by}）"
            _mark_skipped(log, note, now)
            skipped.append({"item_key": log.item_key, "target_id": log.target_id, "reason": note})
            continue

        before = log.before or {}
        restored = {}
        for field in RESTORABLE_FIELDS.get(log.operation, ()):
            if field in before:
                setattr(row, field, before[field])
                restored[field] = before[field]
        row.version = (row.version or 1) + 1
        row.updated_by = actor
        row.updated_at = now

        log.undo_outcome = "reverted"
        log.undo_note = "已恢复写回前旧值"
        log.undone = True
        log.undone_at = now
        reverted.append(
            {
                "item_key": log.item_key,
                "operation": log.operation,
                "target_type": target_type(log.operation),
                "target_id": log.target_id,
                "action": "restored",
                "restored": restored,
            }
        )

    run.status = "undone" if not skipped else "undone_with_conflicts"
    run.updated_at = now
    task.status = "undone"
    task.updated_at = now
    session.commit()

    return {
        "preview_id": run.preview_id,
        "run_id": run.id,
        "task_id": run.task_id,
        "visit_id": run.visit_id,
        "status": run.status,
        "reverted": reverted,
        "skipped": skipped,
        "reason": reason,
        "undone_by": actor,
        "undone_at": clock.iso(now),
        "undo_deadline": clock.iso(deadline),
        "counts": {"reverted": len(reverted), "skipped": len(skipped)},
    }


def _mark_skipped(log, note: str, now) -> None:
    log.undo_outcome = "skipped_conflict"
    log.undo_note = note[:500]
    log.undone = True
    log.undone_at = now
    log.error_code = log.error_code or "SKIPPED_ON_UNDO"


def guard_writeback_allowed(session: Session, run: SaiWritebackRun) -> None:
    """占位：撤回后的再次写回需要新预览，本单不允许直接复用旧 preview_id。"""
    if run.status in {"undone", "undone_with_conflicts"}:
        raise BusinessError("已撤销的预览不能再次写回，请重新生成预览", status_code=409)
