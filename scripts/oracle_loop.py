"""任意输入 → 标准答案可复算（oracle 循环）。

对每一组随机输入（条目种类与条数、取消勾选、故障项、CRM 是否有批量接口），
本脚本先用「输入规格 + 写回前快照」独立推导出标准答案，再去核对：

  1. 写回响应（written / failed / excluded / counts / status）
  2. CRM 桩侧收单记录（请求组数、每组的 item_keys 与成功失败数）
  3. CRM 库内实际状态（需求字段、联系人角色、待办与拜访的活跃条数与标题）
  4. 同一 preview_id 的第二次提交：不新增任何 CRM 请求，响应与首次一致
  5. 失败项重试：只发失败项，已成功项不重写，待办不重复
  6. 24 小时内撤销：update 字段回到写回前快照、新建对象软删除、不再打 CRM

标准答案只从输入与快照推导，不读取实现返回的中间结果，所以「换成任意输入」
依然可以复算。用法：

    python scripts/oracle_loop.py                 # 默认 12 组，固定种子
    python scripts/oracle_loop.py --cases 40 --seed 7
"""
from __future__ import annotations

import argparse
import os
import random
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_DSN = (os.environ.get("SAI_ORACLE_DATABASE_URL") or os.environ.get("SAI_DATABASE_URL") or "").strip()
if not _DSN.startswith("postgresql"):
    raise SystemExit(
        "本单只支持 PostgreSQL 16：请先 export SAI_ORACLE_DATABASE_URL="
        "postgresql+psycopg://postgres@127.0.0.1:5432/sai_oracle"
    )
os.environ["SAI_DATABASE_URL"] = _DSN
os.environ.pop("SAI_CRM_BASE_URL", None)
os.environ["SAI_UNDO_WINDOW_HOURS"] = "24"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app import clock  # noqa: E402
from app.db import create_all, drop_all, get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import (  # noqa: E402
    CrmContact,
    CrmRequirement,
    CrmRequestLog,
    CrmTask,
    CrmVisit,
    SaiMinutesPreview,
    SaiMinutesTask,
    SaiVisit,
)
from app.services import crm_stub  # noqa: E402

OWNER = "sales-001"
ENTERPRISE = "虚构智造集团"
STAGES = ["intake", "qualified", "negotiation"]
ROLES = ["other", "decision_maker", "influencer"]
TAGS = [["场地租赁"], ["场地租赁", "产业资源对接"], ["活动策划"]]


def build_case(rng: random.Random, case_no: int) -> dict:
    """随机出一条预览：1–6 个条目。

    约束（与真实预览一致）：一次预览里同一个对象最多被更新一次，所以
    update_requirement / update_contact_role 各最多一条；建拜访、建待办的
    条目可以重复出现，每次建一个新对象。
    """
    ops = []
    for _ in range(rng.randint(1, 6)):
        ops.append(rng.choice(["create_visit", "create_task"]))
    if rng.random() < 0.7:
        ops.insert(rng.randint(0, len(ops)), "update_requirement")
    if rng.random() < 0.7:
        ops.insert(rng.randint(0, len(ops)), "update_contact_role")
    if "create_task" not in ops:
        ops.append("create_task")

    items = []
    for idx, op in enumerate(ops, start=1):
        key = f"item-{idx}"
        if op == "create_visit":
            items.append({"item_key": key, "operation": op, "target_type": "visit",
                          "payload": {"enterprise_name": ENTERPRISE, "owner_id": OWNER,
                                      "summary": f"第 {case_no}-{idx} 号拜访纪要"}})
        elif op == "create_task":
            items.append({"item_key": key, "operation": op, "target_type": "task",
                          "payload": {"title": f"待办 {case_no}-{idx}", "owner_id": OWNER}})
        elif op == "update_requirement":
            items.append({"item_key": key, "operation": op, "target_type": "requirement",
                          "payload": {"demand_tags": rng.choice(TAGS),
                                      "budget_cents": rng.choice([660_000, 880_000, 1_200_000]),
                                      "stage": rng.choice(STAGES)}})
        else:
            items.append({"item_key": key, "operation": op, "target_type": "contact",
                          "payload": {"role": rng.choice(ROLES)}})

    keys = [i["item_key"] for i in items]
    excluded = sorted(rng.sample(keys, rng.randint(0, min(2, len(keys) - 1))))
    pending = [k for k in keys if k not in excluded]
    fault_count = rng.randint(0, min(2, len(pending)))
    faults = sorted(rng.sample(pending, fault_count))
    return {
        "items": items,
        "excluded": excluded,
        "faults": faults,
        "batch": rng.random() < 0.5,
        "initial": {"demand_tags": rng.choice(TAGS), "budget_cents": 500_000,
                    "stage": "intake", "version": rng.randint(1, 6),
                    "role": rng.choice(ROLES), "title": "行政总监"},
    }


def snapshot() -> dict:
    session = get_session_factory()()
    try:
        req = session.scalar(select(CrmRequirement))
        con = session.scalar(select(CrmContact))
        tasks = list(session.scalars(select(CrmTask).where(CrmTask.deleted_at.is_(None))))
        visits = list(session.scalars(select(CrmVisit).where(CrmVisit.deleted_at.is_(None))))
        return {
            "requirement": {"demand_tags": req.demand_tags, "budget_cents": req.budget_cents,
                            "stage": req.stage, "version": req.version},
            "contact": {"role": con.role, "title": con.title},
            "tasks": sorted(t.title for t in tasks),
            "task_count": len(tasks),
            "visit_count": len(visits),
        }
        # noqa: E501
    finally:
        session.close()


def request_logs() -> list[dict]:
    session = get_session_factory()()
    try:
        rows = list(session.scalars(select(CrmRequestLog).order_by(CrmRequestLog.created_at)))
        return [{"kind": r.kind, "item_count": r.item_count, "ok_count": r.ok_count,
                 "failed_count": r.failed_count, "item_keys": list(r.item_keys)} for r in rows]
    finally:
        session.close()


def seed(case: dict, rng: random.Random) -> dict:
    drop_all()
    create_all()
    crm_stub.clear_faults()
    clock.reset()
    session = get_session_factory()()
    try:
        visit = SaiVisit(enterprise_name=ENTERPRISE, owner_id=OWNER, visited_at=clock.now())
        session.add(visit)
        session.flush()
        task = SaiMinutesTask(visit_id=visit.id, owner_id=OWNER, title="随机纪要")
        req = CrmRequirement(enterprise_name=ENTERPRISE, updated_by="sales-000",
                             demand_tags=case["initial"]["demand_tags"],
                             budget_cents=case["initial"]["budget_cents"],
                             stage=case["initial"]["stage"], version=case["initial"]["version"])
        con = CrmContact(enterprise_name=ENTERPRISE, name="王岚", title=case["initial"]["title"],
                         role=case["initial"]["role"], version=1, updated_by="sales-000")
        session.add_all([task, req, con])
        session.flush()
        items = []
        for raw in case["items"]:
            item = dict(raw)
            item["item_index"] = len(items) + 1
            if item["operation"] == "update_requirement":
                item["target_id"] = req.id
                item["before"] = {"demand_tags": req.demand_tags, "budget_cents": req.budget_cents,
                                  "stage": req.stage}
            if item["operation"] == "update_contact_role":
                item["target_id"] = con.id
                item["before"] = {"role": con.role, "title": con.title}
            items.append(item)
        preview = SaiMinutesPreview(task_id=task.id, items=items, item_count=len(items),
                                    content_hash=f"sha256:oracle-{rng.random():.8f}",
                                    status="pending_review", created_by=OWNER)
        session.add(preview)
        session.commit()
        return {"visit_id": visit.id, "task_id": task.id, "preview_id": preview.id,
                "requirement_id": req.id, "contact_id": con.id, "items": items}
    finally:
        session.close()


def paths(ids: dict) -> dict:
    base = f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback"
    return {"writeback": base, "retry": f"{base}/retry", "undo": f"{base}/undo",
            "confirm": f"/api/sai/previews/{ids['preview_id']}/confirm"}


def apply_items(before: dict, items: list[dict], keys: list[str]) -> dict:
    """把 keys 指定的写操作依次套到写回前快照上，得到「标准答案」状态。"""
    by_key = {i["item_key"]: i for i in items}
    req = dict(before["requirement"])
    role = before["contact"]["role"]
    titles = list(before["tasks"])
    visits = before["visit_count"]
    for key in keys:
        item = by_key[key]
        payload = item["payload"]
        op = item["operation"]
        if op == "update_requirement":
            for field in ("demand_tags", "budget_cents", "stage"):
                req[field] = payload[field]
            req["version"] += 1
        elif op == "update_contact_role":
            role = payload["role"]
        elif op == "create_task":
            titles.append(payload["title"])
        elif op == "create_visit":
            visits += 1
    return {"requirement": req, "role": role, "tasks": sorted(titles), "visit_count": visits}


def expect(case: dict, before: dict) -> dict:
    """标准答案：只由输入与写回前快照推导，不读实现的中间结果。"""
    keys = [i["item_key"] for i in case["items"]]
    pending = [k for k in keys if k not in case["excluded"]]
    failed = [k for k in case["faults"]]
    written = [k for k in pending if k not in case["faults"]]
    calls = 1 if case["batch"] else len(pending)
    return {
        "status": "partially_written" if failed else "written_back",
        "pending": pending, "written": written, "failed": failed, "excluded": case["excluded"],
        "faults": failed,
        "counts": {"written": len(written), "failed": len(failed),
                   "excluded": len(case["excluded"]), "total": len(pending)},
        "state": apply_items(before, case["items"], written),
        "final": apply_items(before, case["items"], pending),
        "calls": calls,
        "call_kind": "batch" if case["batch"] else "single",
        "retry_calls": (1 if case["batch"] else len(failed)) if failed else 0,
    }


def check(label: str, actual, expected, failures: list[str]) -> None:
    if actual != expected:
        failures.append(f"{label}: 期望 {expected!r} / 实际 {actual!r}")


def run_case(case_no: int, rng: random.Random) -> list[str]:
    case = build_case(rng, case_no)
    ids = seed(case, rng)
    before = snapshot()
    want = expect(case, before)
    p = paths(ids)
    failures: list[str] = []

    with TestClient(app) as client:
        client.post(p["confirm"], json={"approver_id": OWNER, "level": "L1"})
        os.environ["SAI_CRM_BATCH_ENABLED"] = "1" if case["batch"] else "0"
        for key in case["faults"]:
            crm_stub.set_fault(key, message=f"注入失败 {key}")

        first = client.post(p["writeback"], json={"preview_id": ids["preview_id"],
                                                  "excluded_items": case["excluded"]})
        check("writeback HTTP", first.status_code, 200, failures)
        body = first.json() if first.status_code == 200 else {}
        check("status", body.get("status"), want["status"], failures)
        check("written", [w["item_key"] for w in body.get("written", [])], want["written"], failures)
        check("failed", [f["item_key"] for f in body.get("failed", [])], want["failed"], failures)
        check("excluded", body.get("excluded"), want["excluded"], failures)
        check("counts", body.get("counts"), want["counts"], failures)

        state = snapshot()
        check("需求字段", state["requirement"], want["state"]["requirement"], failures)
        check("联系人角色", state["contact"]["role"], want["state"]["role"], failures)
        check("待办清单", state["tasks"], want["state"]["tasks"], failures)
        check("拜访条数", state["visit_count"], want["state"]["visit_count"], failures)

        calls = request_logs()
        check("CRM 请求组数", len(calls), want["calls"], failures)
        if calls and case["batch"]:
            check("CRM 请求方式", calls[0]["kind"], "batch", failures)
            check("CRM 首批条目", calls[0]["item_keys"], want["pending"], failures)
            check("CRM 首批失败数", calls[0]["failed_count"], len(want["failed"]), failures)
        elif calls:
            check("CRM 请求方式", {c["kind"] for c in calls}, {"single"}, failures)
            check("CRM 逐项条目", [c["item_keys"] for c in calls],
                  [[key] for key in want["pending"]], failures)
            check("CRM 逐项失败数", [c["failed_count"] for c in calls],
                  [1 if key in want["failed"] else 0 for key in want["pending"]], failures)

        # 同一 preview_id 再提交一次：不新增请求，响应与首次一致（AC1）
        again = client.post(p["writeback"], json={"preview_id": ids["preview_id"], "excluded_items": case["excluded"]})
        check("重放 HTTP", again.status_code, 200, failures)
        replay = again.json() if again.status_code == 200 else {}
        check("重放标记", replay.get("replayed"), True, failures)
        check("重放响应一致", {k: v for k, v in replay.items() if k != "replayed"},
              {k: v for k, v in body.items() if k != "replayed"}, failures)
        check("重放后 CRM 请求组数", len(request_logs()), want["calls"], failures)
        check("重放后待办清单", snapshot()["tasks"], want["state"]["tasks"], failures)

        if want["failed"]:
            crm_stub.clear_faults()
            retried = client.post(p["retry"], json={"preview_id": ids["preview_id"], "item_keys": want["failed"]})
            check("重试 HTTP", retried.status_code, 200, failures)
            rbody = retried.json() if retried.status_code == 200 else {}
            check("重试后状态", rbody.get("status"), "written_back", failures)
            check("重试只发失败项", rbody.get("retried"), want["failed"], failures)
            retry_logs = request_logs()[want["calls"]:]
            if case["batch"]:
                check("重试请求", [r["item_keys"] for r in retry_logs],
                      [want["failed"]] if want["failed"] else [], failures)
            else:
                check("重试请求", [r["item_keys"][0] for r in retry_logs], want["failed"], failures)
            after_retry = snapshot()
            check("重试后需求字段", after_retry["requirement"], want["final"]["requirement"], failures)
            check("重试后待办不重复", after_retry["tasks"], want["final"]["tasks"], failures)
            check("重试后拜访不重复", after_retry["visit_count"], want["final"]["visit_count"], failures)

        undone = client.post(p["undo"], json={"preview_id": ids["preview_id"], "reason": "oracle 循环"})
        check("撤销 HTTP", undone.status_code, 200, failures)
        ubody = undone.json() if undone.status_code == 200 else {}
        check("撤销后状态", ubody.get("status"), "undone", failures)
        check("撤销条数", ubody.get("counts", {}).get("reverted"), len(want["pending"]), failures)
        restored = snapshot()
        check("撤销后需求字段", restored["requirement"]["demand_tags"], before["requirement"]["demand_tags"], failures)
        check("撤销后预算", restored["requirement"]["budget_cents"], before["requirement"]["budget_cents"], failures)
        check("撤销后阶段", restored["requirement"]["stage"], before["requirement"]["stage"], failures)
        check("撤销后联系人角色", restored["contact"]["role"], before["contact"]["role"], failures)
        check("撤销后待办", restored["tasks"], before["tasks"], failures)
        check("撤销后拜访条数", restored["visit_count"], before["visit_count"], failures)
        check("撤销不打 CRM", len(request_logs()), want["calls"] + want["retry_calls"], failures)

    os.environ["SAI_CRM_BATCH_ENABLED"] = "1"
    if failures and os.environ.get("ORACLE_DEBUG"):
        print("DEBUG case:", case)
        print("DEBUG pending:", want["pending"], "faults:", want["faults"], "batch:", case["batch"])
        print("DEBUG calls:", request_logs())
        print("DEBUG body keys:", [w["item_key"] for w in body.get("written", [])])
    return failures


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=12)
    parser.add_argument("--seed", type=int, default=20261206)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    passed = 0
    for n in range(1, args.cases + 1):
        failures = run_case(n, rng)
        if failures:
            print(f"case {n:02d} FAIL")
            for f in failures[:8]:
                print("  - " + f)
        else:
            passed += 1
            print(f"case {n:02d} PASS")
    total = args.cases
    print(f"\n{passed}/{total} cases matched the oracle (seed={args.seed})")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
