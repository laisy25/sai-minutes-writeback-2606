"""预览快照与条目归一化。

预览里的条目由 AI 抽取，条目编号 item-1..N 由预览生成时就固定；
业务员取消勾选时传回来的可能是 item_key，也可能是 1 起的序号，这里统一成 item_key。
"""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import NotFound, ValidationFailed
from app.models import SaiMinutesPreview, SaiMinutesTask


def get_task(session: Session, visit_id: str, task_id: str) -> SaiMinutesTask:
    task = session.get(SaiMinutesTask, task_id)
    if task is None or task.deleted_at is not None:
        raise NotFound("纪要任务不存在", detail={"task_id": task_id})
    if task.visit_id != visit_id:
        raise NotFound("任务不属于该拜访", detail={"visit_id": visit_id, "task_id": task_id})
    return task


def get_preview(session: Session, task_id: str, preview_id: str) -> SaiMinutesPreview:
    preview = session.scalar(
        select(SaiMinutesPreview).where(
            SaiMinutesPreview.id == preview_id,
            SaiMinutesPreview.task_id == task_id,
            SaiMinutesPreview.deleted_at.is_(None),
        )
    )
    if preview is None:
        raise NotFound("写回预览不存在", detail={"preview_id": preview_id, "task_id": task_id})
    return preview


def item_key(item: dict, index: int) -> str:
    return item.get("item_key") or f"item-{index}"


def normalize_items(preview: SaiMinutesPreview) -> list[dict]:
    """给预览条目补上 item_key / item_index，保持顺序稳定。"""
    out = []
    for idx, raw in enumerate(preview.items or [], start=1):
        item = dict(raw)
        item["item_key"] = item_key(item, idx)
        item["item_index"] = idx
        out.append(item)
    return out


def normalize_excluded(raw: list[str | int] | None, items: list[dict]) -> list[str]:
    """把 excluded_items 归一成 item_key 集合，并校验都在预览里。"""
    if not raw:
        return []
    known = [i["item_key"] for i in items]
    by_index = {i["item_index"]: i["item_key"] for i in items}
    resolved: list[str] = []
    unknown: list[str | int] = []
    for value in raw:
        if isinstance(value, bool):
            unknown.append(value)
            continue
        if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
            key = by_index.get(int(value))
        else:
            key = value if value in known else None
        if key is None:
            unknown.append(value)
        elif key not in resolved:
            resolved.append(key)
    if unknown:
        raise ValidationFailed(
            "excluded_items 里有不属于该预览的条目",
            detail={"unknown": unknown, "known_item_keys": known},
        )
    return resolved
