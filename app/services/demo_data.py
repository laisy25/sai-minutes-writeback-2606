"""演示数据：一次拜访 + 一条纪要任务 + 一份 5 条目的写回预览。

只用虚构的企业与人名，不含任何真实信息。测试与 demo 脚本共用这一份，
免得"演示里能跑、用例里跑不通"。
"""
from __future__ import annotations

from app import clock
from app.db import get_session_factory
from app.models import (
    CrmContact,
    CrmRequirement,
    SaiMinutesPreview,
    SaiMinutesTask,
    SaiVisit,
)


def build_items(requirement_id: str, contact_id: str, *, enterprise: str, owner: str) -> list[dict]:
    return [
        {
            "item_key": "item-1",
            "item_index": 1,
            "operation": "create_visit",
            "target_type": "visit",
            "payload": {
                "enterprise_name": enterprise,
                "owner_id": owner,
                "summary": "Q2 场地与产业资源对接需求沟通",
            },
        },
        {
            "item_key": "item-2",
            "item_index": 2,
            "operation": "update_requirement",
            "target_type": "requirement",
            "target_id": requirement_id,
            "before": {"demand_tags": ["场地租赁"], "budget_cents": 500_000, "stage": "intake"},
            "payload": {
                "demand_tags": ["场地租赁", "产业资源对接"],
                "budget_cents": 880_000,
                "stage": "qualified",
            },
        },
        {
            "item_key": "item-3",
            "item_index": 3,
            "operation": "create_task",
            "target_type": "task",
            "payload": {"title": "3 个工作日内出具场地报价", "owner_id": owner},
        },
        {
            "item_key": "item-4",
            "item_index": 4,
            "operation": "update_contact_role",
            "target_type": "contact",
            "target_id": contact_id,
            "before": {"role": "other", "title": "行政总监"},
            "payload": {"role": "decision_maker"},
        },
        {
            "item_key": "item-5",
            "item_index": 5,
            "operation": "create_task",
            "target_type": "task",
            "payload": {"title": "安排园区实地踏勘", "owner_id": owner},
        },
    ]


def seed_scenario(*, owner: str = "sales-001", enterprise: str = "虚构智造集团") -> dict:
    session = get_session_factory()()
    try:
        visit = SaiVisit(enterprise_name=enterprise, owner_id=owner, visited_at=clock.now())
        session.add(visit)
        session.flush()

        task = SaiMinutesTask(visit_id=visit.id, owner_id=owner, title="3 月 12 日拜访纪要")
        requirement = CrmRequirement(
            enterprise_name=enterprise,
            demand_tags=["场地租赁"],
            budget_cents=500_000,
            stage="intake",
            version=3,
            updated_by="sales-000",
        )
        contact = CrmContact(
            enterprise_name=enterprise,
            name="王岚",
            title="行政总监",
            role="other",
            version=2,
            updated_by="sales-000",
        )
        session.add_all([task, requirement, contact])
        session.flush()

        items = build_items(requirement.id, contact.id, enterprise=enterprise, owner=owner)
        preview = SaiMinutesPreview(
            task_id=task.id,
            items=items,
            item_count=len(items),
            content_hash="sha256:demo",
            status="pending_review",
            created_by=owner,
        )
        session.add(preview)
        session.commit()
        return {
            "visit_id": visit.id,
            "task_id": task.id,
            "preview_id": preview.id,
            "requirement_id": requirement.id,
            "contact_id": contact.id,
            "owner": owner,
            "enterprise": enterprise,
            "items": items,
        }
    finally:
        session.close()
