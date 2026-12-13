"""AC3：24 小时内撤销 → update 恢复旧值、新建待办软删除；超过 24 小时 → 409。"""
from __future__ import annotations

from app import clock
from app.db import get_session_factory
from app.models import CrmContact, CrmRequirement, CrmTask, CrmVisit, SaiMinutesTask, SaiWritebackRun
from tests.helpers import (
    confirm,
    crm_request_logs,
    logs,
    row,
    seed_scenario,
    undo,
    writeback,
)


def _written(client, **kwargs):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    resp = writeback(client, ids, **kwargs)
    assert resp.status_code == 200, resp.text
    return ids, resp.json()


def test_undo_restores_updates_and_soft_deletes_created_objects(client):
    ids, written = _written(client)
    requirement_before = row(CrmRequirement, ids["requirement_id"])
    assert requirement_before.stage == "qualified" and requirement_before.version == 4

    resp = undo(client, ids)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "undone"
    assert body["counts"] == {"reverted": 5, "skipped": 0}
    assert [item["item_key"] for item in body["reverted"]] == ["item-1", "item-2", "item-3", "item-4", "item-5"]

    # update 类：字段回到写回前的值，版本号 +1 留痕
    requirement = row(CrmRequirement, ids["requirement_id"])
    assert requirement.demand_tags == ["场地租赁"]
    assert requirement.budget_cents == 500_000
    assert requirement.stage == "intake"
    assert requirement.version == 5
    assert requirement.updated_by == "sales-001"

    contact = row(CrmContact, ids["contact_id"])
    assert contact.role == "other"
    assert contact.version == 4

    # create 类：软删除，不是物理删除
    task_titles = []
    for log in written["written"]:
        if log["target_type"] == "task":
            task = row(CrmTask, log["target_id"])
            assert task.deleted_at is not None
            task_titles.append(task.title)
        if log["target_type"] == "visit":
            visit = row(CrmVisit, log["target_id"])
            assert visit.deleted_at is not None
    assert sorted(task_titles) == ["3 个工作日内出具场地报价", "安排园区实地踏勘"]

    assert row(SaiMinutesTask, ids["task_id"]).status == "undone"
    assert row(SaiWritebackRun, written["run_id"]).status == "undone"

    items = {item["item_key"]: item for item in logs(client, ids)["items"]}
    assert all(item["undone"] for item in items.values())
    assert {item["undo_outcome"] for item in items.values()} == {"reverted"}
    assert items["item-1"]["undo_note"] == "已软删除本次新建对象"
    assert items["item-2"]["undo_note"] == "已恢复写回前旧值"
    # 撤销不触发任何 CRM 写请求（走的是同一套桩的对象模型）
    assert len(crm_request_logs()) == 1


def test_undo_after_24_hours_returns_409(client):
    ids, _ = _written(client)

    clock.advance(24 * 3600 + 1)
    resp = undo(client, ids)

    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "UNDO_WINDOW_EXPIRED"
    assert body["detail"]["undo_window_hours"] == 24
    assert body["detail"]["undo_deadline"] < body["detail"]["now"]
    # 超窗口什么都没改
    assert row(CrmRequirement, ids["requirement_id"]).stage == "qualified"
    assert row(SaiMinutesTask, ids["task_id"]).status == "written_back"


def test_undo_just_inside_the_window_is_allowed(client):
    ids, _ = _written(client)
    clock.advance(24 * 3600 - 5)
    resp = undo(client, ids)
    assert resp.status_code == 200
    assert resp.json()["status"] == "undone"


def test_undo_skips_items_changed_by_someone_else(client):
    ids, _ = _written(client)

    patch = client.patch(
        f"/api/crm/requirements/{ids['requirement_id']}",
        json={"payload": {"stage": "negotiation"}, "actor_id": "sales-002"},
    )
    assert patch.status_code == 200
    assert patch.json()["version"] == 5

    resp = undo(client, ids)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "undone_with_conflicts"
    assert body["counts"]["skipped"] == 1
    assert body["skipped"][0]["item_key"] == "item-2"
    assert "已被他人修改" in body["skipped"][0]["reason"]
    assert "version 4→5" in body["skipped"][0]["reason"]

    # 别人的改动没有被覆盖
    requirement = row(CrmRequirement, ids["requirement_id"])
    assert requirement.stage == "negotiation"
    assert requirement.demand_tags == ["场地租赁", "产业资源对接"]
    assert requirement.updated_by == "sales-002"

    items = {item["item_key"]: item for item in logs(client, ids)["items"]}
    assert items["item-2"]["undo_outcome"] == "skipped_conflict"
    assert items["item-1"]["undo_outcome"] == "reverted"


def test_second_undo_returns_409(client):
    ids, _ = _written(client)
    assert undo(client, ids).status_code == 200

    again = undo(client, ids)
    assert again.status_code == 409
    assert again.json()["code"] == "ALREADY_UNDONE"


def test_undo_before_any_writeback_returns_409(client):
    ids = seed_scenario()
    resp = undo(client, ids)
    assert resp.status_code == 409
    assert resp.json()["code"] == "NOTHING_TO_UNDO"


def test_undo_after_partial_writeback_reverts_only_what_was_written(client):
    from app.services import crm_stub

    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    crm_stub.set_fault("item-3", "CRM_VALIDATION_FAILED", "待办缺少责任人 userId")
    assert writeback(client, ids).json()["status"] == "partially_written"

    body = undo(client, ids).json()
    assert body["status"] == "undone"
    assert [item["item_key"] for item in body["reverted"]] == ["item-1", "item-2", "item-4", "item-5"]
    assert row(CrmRequirement, ids["requirement_id"]).budget_cents == 500_000
    assert row(SaiMinutesTask, ids["task_id"]).status == "undone"


def test_writeback_after_undo_is_rejected_with_409(client):
    """撤销后同一 preview_id 不能再写回（需重新生成预览），也不能假装成功回放。"""
    ids, _ = _written(client)
    assert undo(client, ids).status_code == 200

    again = writeback(client, ids)

    assert again.status_code == 409, again.text
    body = again.json()
    assert body["code"] == "PREVIEW_ALREADY_UNDONE"
    assert body["detail"]["status"] == "undone"
    assert body["detail"]["preview_id"] == ids["preview_id"]
    # 没有再打 CRM，任务也仍停在 undone
    assert len(crm_request_logs()) == 1, "已撤销的预览又打了一次 CRM"
    assert row(SaiMinutesTask, ids["task_id"]).status == "undone"


def test_undo_without_preview_id_ignores_a_newer_inflight_run(client):
    """不带 preview_id 的撤销要挑最近一次**已完成**的执行，不能挑到进行中的那条。

    PostgreSQL 的 `order by completed_at desc` 默认 NULLS FIRST，进行中的执行（completed_at 为空）
    会排到已完成的前面，于是撤销会被误判成「还没写回完成」。
    """
    ids, _ = _written(client)

    session = get_session_factory()()
    try:
        session.add(
            SaiWritebackRun(
                preview_id="preview-inflight",
                task_id=ids["task_id"],
                visit_id=ids["visit_id"],
                status="writing",
                attempts=1,
                total_items=5,
                created_by="sales-002",
            )
        )
        session.commit()
    finally:
        session.close()

    resp = client.post(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback/undo",
        json={"reason": "不带 preview_id 的撤销"},
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["preview_id"] == ids["preview_id"]
    assert body["status"] == "undone"
