"""执行前的复核闸门 ensure_approved。

L1：业务员在预览页点「确认并写回」，前端先调复核队列审批接口（本单用同库表桩住，
POST /api/sai/previews/{preview_id}/confirm），把本人确认落成一条 approved 记录；
写回接口只读判断，没有通过就 409 REVIEW_REQUIRED —— 不让「点一下写回」绕过复核。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.config import get_settings
from app.errors import NotFound, ReviewRequired
from app.models import SaiMinutesPreview, SaiReviewApproval


def _latest(session: Session, preview_id: str, level: str) -> SaiReviewApproval | None:
    return session.scalar(
        select(SaiReviewApproval)
        .where(SaiReviewApproval.preview_id == preview_id, SaiReviewApproval.level == level)
        .order_by(SaiReviewApproval.created_at.desc())
    )


def ensure_approved(session: Session, preview: SaiMinutesPreview) -> SaiReviewApproval:
    settings = get_settings()
    level = settings.review_level
    row = _latest(session, preview.id, level)

    if level == "L1":
        # L1 是本人确认：审批人必须就是预览的发起人
        ok = row is not None and row.status == "approved" and row.approver_id == preview.created_by
    else:
        ok = row is not None and row.status == "approved"

    if not ok:
        raise ReviewRequired(
            "未完成复核确认，不能写回",
            detail={
                "preview_id": preview.id,
                "required_level": level,
                "approval_status": row.status if row else None,
                "approver_id": row.approver_id if row else None,
                "preview_owner": preview.created_by,
            },
        )
    return row


def confirm_preview(
    session: Session, preview: SaiMinutesPreview, *, approver_id: str, level: str = "L1", note: str | None = None
) -> SaiReviewApproval:
    """复核队列审批接口（L1 本人确认 / L2 主管审批）。"""
    if level not in {"L1", "L2"}:
        raise NotFound("不支持的复核层级", detail={"level": level})
    row = _latest(session, preview.id, level)
    if row is None:
        row = SaiReviewApproval(
            preview_id=preview.id,
            task_id=preview.task_id,
            level=level,
            status="approved",
            approver_id=approver_id,
            note=note,
            decided_at=clock.now(),
            created_by=approver_id,
        )
        session.add(row)
    else:
        row.status = "approved"
        row.approver_id = approver_id
        row.note = note
        row.decided_at = clock.now()
        row.updated_at = clock.now()
    preview.status = "approved"
    session.commit()
    return row
