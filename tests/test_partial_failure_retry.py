"""AC2：第 3 项失败 → partially_written，前 2 项成功且有日志，失败项单独重试后成功。"""
from __future__ import annotations

from app.models import CrmRequirement, CrmTask, SaiMinutesTask
from app.services import crm_stub
from tests.helpers import (
    confirm,
    crm_request_logs,
    crm_tasks,
    logs,
    retry,
    row,
    seed_scenario,
    writeback,
)


def _partial_setup(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    crm_stub.set_fault("item-3", "CRM_VALIDATION_FAILED", "待办缺少责任人 userId")
    resp = writeback(client, ids)
    assert resp.status_code == 200, resp.text
    return ids, resp.json()


def test_third_item_failure_marks_partially_written(client):
    ids, body = _partial_setup(client)

    assert body["status"] == "partially_written"
    assert body["task_status"] == "partially_written"
    assert [item["item_key"] for item in body["written"]] == ["item-1", "item-2", "item-4", "item-5"]
    assert body["failed"] == [
        {
            "item_key": "item-3",
            "operation": "create_task",
            "code": "CRM_VALIDATION_FAILED",
            "message": "待办缺少责任人 userId",
        }
    ]
    assert body["counts"] == {"written": 4, "failed": 1, "excluded": 0, "total": 5}
    assert row(SaiMinutesTask, ids["task_id"]).status == "partially_written"


def test_successful_items_are_not_rolled_back_and_are_logged(client):
    ids, _ = _partial_setup(client)

    requirement = row(CrmRequirement, ids["requirement_id"])
    assert requirement.stage == "qualified"
    assert requirement.budget_cents == 880_000
    assert requirement.demand_tags == ["场地租赁", "产业资源对接"]

    items = {item["item_key"]: item for item in logs(client, ids)["items"]}
    assert items["item-1"]["status"] == "succeeded"
    assert items["item-1"]["target_id"]
    assert items["item-2"]["status"] == "succeeded"
    assert items["item-2"]["before"] == {
        "demand_tags": ["场地租赁"],
        "budget_cents": 500_000,
        "stage": "intake",
    }
    assert items["item-2"]["after"]["version"] == 4
    assert items["item-3"]["status"] == "failed"
    assert items["item-3"]["error_code"] == "CRM_VALIDATION_FAILED"
    assert items["item-3"]["error_message"] == "待办缺少责任人 userId"
    assert items["item-4"]["status"] == "succeeded"
    assert items["item-5"]["status"] == "succeeded"

    # 一次批量请求把 5 项都发出去，桩侧按项记录成功/失败
    requests = crm_request_logs()
    assert len(requests) == 1
    assert requests[0].item_count == 5
    assert requests[0].ok_count == 4
    assert requests[0].failed_count == 1
    # 失败项的待办没建出来，另一条待办正常
    assert [task.title for task in crm_tasks()] == ["安排园区实地踏勘"]


def test_retry_only_the_failed_item(client):
    ids, _ = _partial_setup(client)
    crm_stub.clear_faults()

    resp = retry(client, ids, ["item-3"])
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["retried"] == ["item-3"]
    assert body["status"] == "written_back"
    assert body["task_status"] == "written_back"
    assert body["attempts"] == 2
    assert body["failed"] == []
    assert [item["item_key"] for item in body["written"]] == ["item-1", "item-2", "item-3", "item-4", "item-5"]
    assert row(SaiMinutesTask, ids["task_id"]).status == "written_back"

    # 重试只发 1 项，不是把 5 项重发一遍
    requests = crm_request_logs()
    assert len(requests) == 2
    assert requests[1].item_keys == ["item-3"]
    assert requests[1].failed_count == 0

    items = [item for item in logs(client, ids)["items"] if item["item_key"] == "item-3"]
    assert [(item["attempt"], item["status"]) for item in items] == [(1, "failed"), (2, "succeeded")]
    assert items[1]["target_id"]
    assert sorted(task.title for task in crm_tasks()) == ["3 个工作日内出具场地报价", "安排园区实地踏勘"]
    assert len({task.dedupe_key for task in crm_tasks()}) == 2


def test_retry_rejects_items_that_did_not_fail(client):
    ids, _ = _partial_setup(client)
    crm_stub.clear_faults()

    resp = retry(client, ids, ["item-1"])
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["detail"]["not_failed"] == ["item-1"]
    assert body["detail"]["failed_item_keys"] == ["item-3"]
    assert len(crm_request_logs()) == 1, "被拒绝的重试不应该打到 CRM"


def test_retry_when_nothing_failed_returns_409(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    assert writeback(client, ids).status_code == 200

    resp = retry(client, ids, ["item-3"])
    assert resp.status_code == 409
    assert resp.json()["code"] == "NOTHING_TO_RETRY"


def test_still_failing_retry_keeps_partially_written(client):
    ids, _ = _partial_setup(client)

    resp = retry(client, ids, ["item-3"])
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "partially_written"
    assert body["failed"][0]["item_key"] == "item-3"
    assert body["attempts"] == 2
    assert len(crm_tasks()) == 1


def test_retry_unknown_item_is_rejected(client):
    ids, _ = _partial_setup(client)
    resp = retry(client, ids, ["item-9"])
    assert resp.status_code == 422
    assert resp.json()["detail"]["unknown"] == ["item-9"]


def test_failed_item_target_is_not_left_behind(client):
    ids, _ = _partial_setup(client)
    items = {item["item_key"]: item for item in logs(client, ids)["items"]}
    assert items["item-3"]["target_id"] is None
    assert row(CrmTask, items["item-3"]["target_id"] or "nonexistent") is None
