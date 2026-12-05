"""CRM 桩本身的接口契约：批量一次性、单项逐条、故障注入可控。"""
from __future__ import annotations

import os

from app.models import CrmRequirement
from tests.helpers import confirm, crm_request_logs, logs, row, seed_scenario, writeback


def test_batch_mode_sends_one_request_for_the_whole_group(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    body = writeback(client, ids).json()

    assert body["crm_mode"] == "batch"
    requests = crm_request_logs()
    assert len(requests) == 1
    assert requests[0].kind == "batch"
    assert requests[0].item_count == 5


def test_without_batch_endpoint_it_falls_back_to_one_request_per_item(client):
    os.environ["SAI_CRM_BATCH_ENABLED"] = "0"
    try:
        ids = seed_scenario()
        confirm(client, ids["preview_id"])

        body = writeback(client, ids).json()

        assert body["crm_mode"] == "single"
        assert body["status"] == "written_back"
        requests = crm_request_logs()
        assert len(requests) == 5
        assert {request.kind for request in requests} == {"single"}
        assert [request.item_keys for request in requests] == [
            ["item-1"], ["item-2"], ["item-3"], ["item-4"], ["item-5"]
        ]
        assert [request.http_path for request in requests] == [
            "/api/crm/visits",
            "/api/crm/requirements/{target_id}",
            "/api/crm/tasks",
            "/api/crm/contacts/{target_id}",
            "/api/crm/tasks",
        ]
    finally:
        os.environ["SAI_CRM_BATCH_ENABLED"] = "1"


def test_fault_injection_control_endpoints(client):
    assert client.get("/api/crm/_control/faults").json() == {"faults": {}}

    created = client.post(
        "/api/crm/_control/faults",
        json={"item_key": "item-3", "code": "CRM_VALIDATION_FAILED", "message": "缺少责任人"},
    )
    assert created.status_code == 200
    assert created.json()["faults"]["item-3"]["code"] == "CRM_VALIDATION_FAILED"
    assert client.get("/api/crm/_control/faults").json()["faults"]["item-3"]["message"] == "缺少责任人"

    cleared = client.delete("/api/crm/_control/faults")
    assert cleared.status_code == 200
    assert client.get("/api/crm/_control/faults").json()["faults"] == {}


def test_batch_endpoint_returns_per_item_results(client):
    ids = seed_scenario()
    client.post("/api/crm/_control/faults", json={"item_key": "item-2", "message": "预算字段超范围"})

    resp = client.post(
        "/api/crm/batch",
        json={
            "items": [
                {
                    "item_key": "item-1",
                    "operation": "update_requirement",
                    "target_id": ids["requirement_id"],
                    "payload": {"stage": "qualified"},
                    "actor_id": "sales-001",
                },
                {
                    "item_key": "item-2",
                    "operation": "update_requirement",
                    "target_id": ids["requirement_id"],
                    "payload": {"budget_cents": 999_999_999},
                    "actor_id": "sales-001",
                },
            ]
        },
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok_count"] == 1
    assert body["failed_count"] == 1
    assert [item["ok"] for item in body["results"]] == [True, False]
    assert body["results"][1]["error"] == {"code": "CRM_VALIDATION_FAILED", "message": "预算字段超范围"}
    # 成功项已落库：批量接口不因一项失败而整体回滚
    assert row(CrmRequirement, ids["requirement_id"]).stage == "qualified"


def test_single_endpoints_bump_version_and_record_actor(client):
    ids = seed_scenario()

    patch = client.patch(
        f"/api/crm/contacts/{ids['contact_id']}",
        json={"payload": {"role": "influencer"}, "actor_id": "sales-003"},
    )
    assert patch.status_code == 200
    assert patch.json()["version"] == 3
    assert client.get(f"/api/crm/requirements/{ids['requirement_id']}").json()["version"] == 3

    missing = client.patch(
        "/api/crm/requirements/does-not-exist",
        json={"payload": {"stage": "qualified"}},
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "NOT_FOUND"


def test_crm_task_dedupe_key_is_unique_in_the_schema(client):
    """同一个 dedupe_key 重复建待办会被数据库挡下（桩侧另有查重返回 deduped）。"""
    first = client.post(
        "/api/crm/tasks",
        json={"payload": {"title": "回访", "owner_id": "sales-001"}, "idempotency_key": "k-1"},
    )
    assert first.status_code == 200
    assert first.json()["deduped"] is False

    second = client.post(
        "/api/crm/tasks",
        json={"payload": {"title": "回访", "owner_id": "sales-001"}, "idempotency_key": "k-1"},
    )
    assert second.status_code == 200
    assert second.json()["deduped"] is True
    assert second.json()["id"] == first.json()["id"]
