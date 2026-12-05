"""AC4：没有完成复核确认就直接写回 → 409 REVIEW_REQUIRED。"""
from __future__ import annotations

from app.models import SaiMinutesTask
from tests.helpers import confirm, crm_request_logs, logs, row, seed_scenario, writeback


def test_writeback_without_approval_returns_409_review_required(client):
    ids = seed_scenario()

    resp = writeback(client, ids)

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "REVIEW_REQUIRED"
    assert body["detail"]["preview_id"] == ids["preview_id"]
    assert body["detail"]["required_level"] == "L1"
    assert body["detail"]["approval_status"] is None
    # 闸门在 CRM 之前：一次写接口都没发出去，一条日志都没落
    assert crm_request_logs() == []
    assert logs(client, ids)["items"] == []
    assert row(SaiMinutesTask, ids["task_id"]).status == "previewed"


def test_l1_confirmation_must_come_from_the_preview_owner(client):
    ids = seed_scenario()

    assert confirm(client, ids["preview_id"], approver="manager-9").status_code == 200
    denied = writeback(client, ids)
    assert denied.status_code == 409
    assert denied.json()["code"] == "REVIEW_REQUIRED"
    # 有他人确认也不算：L1 是本人确认
    assert denied.json()["detail"]["approval_status"] == "approved"
    assert denied.json()["detail"]["approver_id"] == "manager-9"
    assert crm_request_logs() == []

    assert confirm(client, ids["preview_id"], approver="sales-001").status_code == 200
    assert writeback(client, ids).status_code == 200
    assert len(crm_request_logs()) == 1


def test_confirm_endpoint_returns_the_decision(client):
    ids = seed_scenario()

    resp = confirm(client, ids["preview_id"], approver="sales-001")

    assert resp.status_code == 200
    body = resp.json()
    assert body == {
        "preview_id": ids["preview_id"],
        "task_id": ids["task_id"],
        "level": "L1",
        "status": "approved",
        "approver_id": "sales-001",
        "decided_at": body["decided_at"],
    }
    assert body["decided_at"]


def test_unknown_preview_is_404(client):
    ids = seed_scenario()
    resp = client.post(
        f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback",
        json={"preview_id": "no-such-preview"},
    )
    assert resp.status_code == 404
    assert resp.json()["code"] == "NOT_FOUND"
