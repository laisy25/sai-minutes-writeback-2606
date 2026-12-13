"""AC1：同一 preview_id 提交 2 次，CRM 桩只收到 1 组请求，待办不重复。"""
from __future__ import annotations

from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import clock
from app.db import get_engine, get_session_factory
from app.models import CrmRequirement, CrmVisit, SaiMinutesTask, SaiWritebackLog, SaiWritebackRun
from tests.helpers import (
    confirm,
    crm_request_logs,
    crm_tasks,
    logs,
    row,
    seed_scenario,
    writeback,
)


def test_same_preview_id_twice_hits_crm_once(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    first = writeback(client, ids)
    second = writeback(client, ids)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    body1, body2 = first.json(), second.json()
    assert body1["status"] == "written_back"
    assert body2["status"] == "written_back"
    assert body2["replayed"] is True
    assert first.headers.get("X-Idempotent-Replay") is None
    assert second.headers.get("X-Idempotent-Replay") == "true"
    # 首次结果原样返回
    assert body2["written"] == body1["written"]
    assert body2["failed"] == body1["failed"] == []
    assert body2["counts"] == body1["counts"]

    requests = crm_request_logs()
    assert len(requests) == 1, f"CRM 收到了 {len(requests)} 组请求"
    assert requests[0].kind == "batch"
    assert requests[0].item_count == 5
    assert requests[0].failed_count == 0
    assert requests[0].item_keys == ["item-1", "item-2", "item-3", "item-4", "item-5"]


def test_replay_does_not_create_a_second_todo(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    writeback(client, ids)
    writeback(client, ids)
    writeback(client, ids)

    tasks = crm_tasks()
    assert len(tasks) == 2, [t.title for t in tasks]
    assert {t.title for t in tasks} == {"3 个工作日内出具场地报价", "安排园区实地踏勘"}
    dedupe_keys = [t.dedupe_key for t in tasks]
    assert len(set(dedupe_keys)) == 2
    assert all(key.startswith(f"sai:{ids['preview_id']}:") for key in dedupe_keys)


def test_task_and_run_status_after_full_success(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    body = writeback(client, ids).json()

    assert body["status"] == "written_back"
    assert body["task_status"] == "written_back"
    assert body["crm_mode"] == "batch"
    assert row(SaiMinutesTask, ids["task_id"]).status == "written_back"

    items = logs(client, ids)["items"]
    assert len(items) == 5
    assert {item["status"] for item in items} == {"succeeded"}
    assert [item["target_type"] for item in items] == ["visit", "requirement", "task", "contact", "task"]


def test_preview_id_is_unique_so_the_race_is_rejected_by_the_database(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    writeback(client, ids)

    inspector = inspect(get_engine())
    unique_sets = [tuple(c["column_names"]) for c in inspector.get_unique_constraints("sai_writeback_runs")]
    unique_sets += [tuple(i["column_names"]) for i in inspector.get_indexes("sai_writeback_runs") if i["unique"]]
    assert ("preview_id",) in unique_sets

    session = get_session_factory()()
    try:
        clone = SaiWritebackRun(
            preview_id=ids["preview_id"], task_id=ids["task_id"], visit_id=ids["visit_id"],
            status="writing", total_items=5, created_by="sales-001",
        )
        session.add(clone)
        try:
            session.commit()
            raise AssertionError("唯一索引没有挡住重复 preview_id")
        except Exception as exc:  # IntegrityError
            assert "UNIQUE" in str(exc).upper() or "unique" in str(exc)
            session.rollback()
    finally:
        session.close()


def test_resume_after_crash_writes_only_remaining_items(client):
    """模拟执行到第 3 项时进程挂掉：重进同一 preview_id 只补写剩下的 2 项。"""
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    session = get_session_factory()()
    try:
        run = SaiWritebackRun(
            preview_id=ids["preview_id"], task_id=ids["task_id"], visit_id=ids["visit_id"],
            status="writing", attempts=1, total_items=5, batch_mode="batch", created_by="sales-001",
        )
        session.add(run)
        session.flush()
        for index, item in enumerate(ids["items"][:3], start=1):
            session.add(
                SaiWritebackLog(
                    run_id=run.id, preview_id=ids["preview_id"], task_id=ids["task_id"],
                    item_key=item["item_key"], item_index=index, operation=item["operation"],
                    target_type=item["target_type"], target_id=item.get("target_id") or "crashed-target",
                    before=item.get("before"), after={"version": 1}, status="succeeded",
                    attempt=1, created_object=item["operation"].startswith("create_"),
                )
            )
        session.commit()
    finally:
        session.close()

    resp = writeback(client, ids)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "written_back"
    assert body["attempts"] == 2
    assert [item["item_key"] for item in body["written"]] == [f"item-{i}" for i in range(1, 6)]

    requests = crm_request_logs()
    assert len(requests) == 1
    assert requests[0].item_keys == ["item-4", "item-5"], "已成功的项被重复写了一次"


def test_concurrent_duplicate_submission_returns_409_writeback_in_progress(client, monkeypatch):
    """并发：插入执行记录时被唯一索引挡下，且对手还没写完成 → 409，不能假装成功也不能 500。"""
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    original_commit = Session.commit
    state = {"raised": False}

    def flaky_commit(self):
        if not state["raised"]:
            state["raised"] = True
            raise IntegrityError("insert into sai_writeback_runs", {}, Exception("duplicate key value"))
        return original_commit(self)

    monkeypatch.setattr(Session, "commit", flaky_commit)
    resp = writeback(client, ids)
    monkeypatch.undo()

    assert resp.status_code == 409, resp.text
    body = resp.json()
    assert body["code"] == "WRITEBACK_IN_PROGRESS"
    assert body["detail"]["preview_id"] == ids["preview_id"]
    # 抢输的那一方一个 CRM 请求都不发
    assert crm_request_logs() == []


def test_concurrent_duplicate_while_first_is_in_flight_returns_409(client):
    """真实并发：先到的请求已经插入执行记录、正卡在 CRM 调用里，后到的必须 409。

    上一版只覆盖了「两个请求同时插入执行记录、唯一索引挡下后到者」这一个瞬间；真实并发里
    更常见的窗口是「执行记录已提交、CRM 还没返回」，此时后到的请求会看到 status=writing 的
    记录，被当成崩溃续写，于是把同一组条目再写一遍（多一条拜访、version 多 bump 一次）。
    这一版用 PostgreSQL advisory lock 把整个执行段罩住，后到的请求直接 409 且不打 CRM。
    """
    import threading

    from app.services import writeback as writeback_service
    from app.services.crm_client import CrmWriteClient, InProcessCrmTransport

    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    entered = threading.Event()
    release = threading.Event()
    holder: dict[str, str] = {}

    class GateTransport(InProcessCrmTransport):
        supports_batch = True

        def submit_batch(self, calls):
            entered.set()
            assert release.wait(30), "先到的请求一直没被放行"
            return super().submit_batch(calls)

    def first_request():
        session = get_session_factory()()
        try:
            body, _ = writeback_service.execute_writeback(
                session,
                visit_id=ids["visit_id"],
                task_id=ids["task_id"],
                preview_id=ids["preview_id"],
                excluded_items=[],
                actor="sales-001",
                client=CrmWriteClient(GateTransport()),
            )
            holder["status"] = body["status"]
        finally:
            session.close()

    thread = threading.Thread(target=first_request, daemon=True)
    thread.start()
    try:
        assert entered.wait(20), "先到的请求没有走到 CRM"
        resp = writeback(client, ids)
    finally:
        release.set()
        thread.join(30)

    assert holder.get("status") == "written_back"
    assert resp.status_code == 409, resp.text
    assert resp.json()["code"] == "WRITEBACK_IN_PROGRESS"
    assert len(crm_request_logs()) == 1
    session = get_session_factory()()
    try:
        assert len(list(session.scalars(select(CrmVisit)))) == 1, "并发请求把拜访写了两遍"
        requirement = session.get(CrmRequirement, ids["requirement_id"])
        assert requirement is not None and requirement.version == 4, "需求 version 被并发请求多 bump 了一次"
    finally:
        session.close()


def test_excluded_items_are_not_written_but_stay_in_the_log(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    resp = writeback(client, ids, excluded=["item-5", 4])
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert body["status"] == "written_back"
    assert body["excluded"] == ["item-4", "item-5"]
    assert [w["item_key"] for w in body["written"]] == ["item-1", "item-2", "item-3"]
    requests = crm_request_logs()
    assert requests[0].item_keys == ["item-1", "item-2", "item-3"]

    items = {item["item_key"]: item for item in logs(client, ids)["items"]}
    assert items["item-4"]["status"] == "excluded"
    assert items["item-4"]["operation"] == "update_contact_role"
    assert items["item-5"]["status"] == "excluded"
    assert items["item-1"]["status"] == "succeeded"


def test_unknown_excluded_item_is_rejected_before_any_crm_call(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])

    resp = writeback(client, ids, excluded=["item-99"])
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["detail"]["unknown"] == ["item-99"]
    assert crm_request_logs() == []


def test_undo_deadline_is_24_hours_after_completion(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    body = writeback(client, ids).json()

    completed = clock.as_aware(
        row(SaiWritebackRun, body["run_id"]).completed_at  # type: ignore[union-attr]
    )
    deadline = clock.as_aware(row(SaiWritebackRun, body["run_id"]).undo_deadline)  # type: ignore[union-attr]
    assert (deadline - completed).total_seconds() == 24 * 3600
    assert body["undo_window_hours"] == 24


def test_logs_endpoint_lists_every_item_with_attempt(client):
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    writeback(client, ids)

    payload = logs(client, ids)
    assert payload["task_status"] == "written_back"
    assert payload["run_status"] == "written_back"
    assert [item["item_index"] for item in payload["items"]] == [1, 2, 3, 4, 5]
    assert all(item["attempt"] == 1 for item in payload["items"])


def test_all_rows_carry_org_site_and_audit_columns(client):
    """统一技术约定：业务表都带 org_id/site_id/created_at/created_by/updated_at/deleted_at。"""
    ids = seed_scenario()
    confirm(client, ids["preview_id"])
    body = writeback(client, ids).json()

    session = get_session_factory()()
    try:
        run = session.scalar(select(SaiWritebackRun).where(SaiWritebackRun.preview_id == ids["preview_id"]))
        assert run is not None
        assert run.org_id and run.site_id and run.created_at and run.updated_at
        assert run.created_by == "sales-001"
        assert run.deleted_at is None
        assert run.response["status"] == body["status"]
    finally:
        session.close()
