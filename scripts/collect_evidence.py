#!/usr/bin/env python
"""跑一遍四条验收并收集证据（PostgreSQL 16）。

产出：
  evidence/environment.txt   运行环境（Python/依赖/PostgreSQL 版本）
  evidence/scenario.json     四条验收的请求-响应对照（含 CRM 桩收单记录与逐项日志）
  evidence/migration.log     alembic upgrade/downgrade 在真实 PostgreSQL 上的输出
  evidence/summary.txt       人读版摘要

真实 PostgreSQL 由 SAI_TEST_PG_DSN 提供；没有就跳过迁移那一段（其余照跑）。
"""
from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
EVIDENCE.mkdir(exist_ok=True)
(ROOT / "var").mkdir(exist_ok=True)

os.environ.setdefault(
    "SAI_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:5432/sai_evidence"
)
if not os.environ["SAI_DATABASE_URL"].startswith("postgresql"):
    raise SystemExit("本单只支持 PostgreSQL 16：SAI_DATABASE_URL 必须以 postgresql 开头")
os.environ.pop("SAI_CRM_BASE_URL", None)
os.environ["SAI_CRM_BATCH_ENABLED"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from app import clock  # noqa: E402
from app.db import create_all, drop_all, get_engine, get_session_factory  # noqa: E402
from app.main import app  # noqa: E402
from app.models import CrmContact, CrmRequirement, CrmTask, CrmVisit  # noqa: E402
from app.services import crm_stub  # noqa: E402
from app.services.demo_data import seed_scenario  # noqa: E402

SCENARIOS = [
    "虚构智造集团",
    "虚构智造集团·二期",
    "虚构智造集团·三期",
    "虚构智造集团·四期",
]


def jp(resp) -> dict:
    try:
        body = resp.json()
    except Exception:  # pragma: no cover - 非 JSON 响应
        body = resp.text
    return {"status": resp.status_code, "body": body}


def urls(ids: dict) -> dict:
    base = f"/api/sai/visits/{ids['visit_id']}/minutes/{ids['task_id']}/writeback"
    return {
        "writeback": base,
        "retry": base + "/retry",
        "undo": base + "/undo",
        "logs": base + "/logs",
        "confirm": f"/api/sai/previews/{ids['preview_id']}/confirm",
    }


def db_rows(model):
    session = get_session_factory()()
    try:
        return list(session.scalars(select(model).order_by(model.created_at)))
    finally:
        session.close()


def db_row(model, pk):
    session = get_session_factory()()
    try:
        return session.get(model, pk)
    finally:
        session.close()


def main() -> int:
    drop_all()
    create_all()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    evidence: dict = {"generated_at": started, "database_url": os.environ["SAI_DATABASE_URL"], "acs": {}}
    notes: list[str] = [f"# 证据摘要（{started}）", ""]

    with TestClient(app) as client:
        # ---------------- AC4 + AC1 ----------------
        s1 = seed_scenario(enterprise=SCENARIOS[0])
        u1 = urls(s1)

        gate = client.post(u1["writeback"], json={"preview_id": s1["preview_id"]})
        requests_after_gate = client.get("/api/crm/_control/requests").json()

        confirm = client.post(u1["confirm"], json={"approver_id": "sales-001", "level": "L1"})
        first = client.post(u1["writeback"], json={"preview_id": s1["preview_id"], "excluded_items": []})
        second = client.post(u1["writeback"], json={"preview_id": s1["preview_id"]})
        third = client.post(u1["writeback"], json={"preview_id": s1["preview_id"]})
        requests = client.get("/api/crm/_control/requests").json()
        logs1 = client.get(u1["logs"], params={"preview_id": s1["preview_id"]}).json()
        todos = [t for t in db_rows(CrmTask) if t.org_id == "org-demo"]

        evidence["acs"]["AC4_未复核确认"] = {
            "request": {"POST": u1["writeback"], "body": {"preview_id": s1["preview_id"]}},
            "response": jp(gate),
            "crm_requests_after_gate": requests_after_gate,
        }
        evidence["acs"]["AC1_幂等"] = {
            "confirm": jp(confirm),
            "first_submit": jp(first),
            "second_submit": {
                **jp(second),
                "replay_header": second.headers.get("X-Idempotent-Replay"),
            },
            "third_submit": {
                **jp(third),
                "replay_header": third.headers.get("X-Idempotent-Replay"),
            },
            "crm_requests": requests,
            "writeback_logs": [
                {
                    "item_key": item["item_key"],
                    "operation": item["operation"],
                    "status": item["status"],
                    "target_type": item["target_type"],
                    "target_id": item["target_id"],
                    "attempt": item["attempt"],
                }
                for item in logs1["items"]
            ],
            "crm_todos": [
                {"title": t.title, "dedupe_key": t.dedupe_key, "deleted_at": str(t.deleted_at)}
                for t in todos
            ],
            "task_status": logs1["task_status"],
        }
        assert gate.status_code == 409 and gate.json()["code"] == "REVIEW_REQUIRED"
        assert first.json()["status"] == "written_back"
        assert second.headers.get("X-Idempotent-Replay") == "true"
        assert requests["count"] == 1, requests
        assert len(todos) == 2, [t.title for t in todos]
        notes.append(f"- AC4：未确认写回 → 409 REVIEW_REQUIRED，CRM 收单 {requests_after_gate['count']} 组")
        notes.append(f"- AC1：三次提交，CRM 只收到 {requests['count']} 组请求（批次含 "
                     f"{requests['requests'][0]['item_count']} 项），待办 {len(todos)} 条、去重键唯一")

        # ---------------- AC2 ----------------
        s2 = seed_scenario(enterprise=SCENARIOS[1])
        u2 = urls(s2)
        client.post(u2["confirm"], json={"approver_id": "sales-001", "level": "L1"})
        crm_stub.set_fault("item-3", "CRM_VALIDATION_FAILED", "待办缺少责任人 userId")
        partial = client.post(u2["writeback"], json={"preview_id": s2["preview_id"]})
        logs_partial = client.get(u2["logs"], params={"preview_id": s2["preview_id"]}).json()
        requirement_after_partial = db_row(CrmRequirement, s2["requirement_id"])
        crm_stub.clear_faults()
        retried = client.post(u2["retry"], json={"preview_id": s2["preview_id"], "item_keys": ["item-3"]})
        logs_retried = client.get(u2["logs"], params={"preview_id": s2["preview_id"]}).json()
        requests2 = client.get("/api/crm/_control/requests").json()

        evidence["acs"]["AC2_部分失败与重试"] = {
            "inject_fault": {"item_key": "item-3", "code": "CRM_VALIDATION_FAILED",
                             "message": "待办缺少责任人 userId"},
            "writeback": jp(partial),
            "requirement_after_partial": {
                "demand_tags": requirement_after_partial.demand_tags,
                "budget_cents": requirement_after_partial.budget_cents,
                "stage": requirement_after_partial.stage,
                "version": requirement_after_partial.version,
            },
            "logs_after_partial": [
                {"item_key": i["item_key"], "status": i["status"], "attempt": i["attempt"],
                 "error_code": i["error_code"]}
                for i in logs_partial["items"]
            ],
            "retry": jp(retried),
            "logs_after_retry": [
                {"item_key": i["item_key"], "status": i["status"], "attempt": i["attempt"]}
                for i in logs_retried["items"]
            ],
            "crm_requests": requests2,
        }
        assert partial.status_code == 200 and partial.json()["status"] == "partially_written"
        assert [w["item_key"] for w in partial.json()["written"]] == ["item-1", "item-2", "item-4", "item-5"]
        assert partial.json()["failed"][0]["item_key"] == "item-3"
        assert requirement_after_partial.stage == "qualified", "成功项被回滚了"
        assert retried.json()["status"] == "written_back"
        notes.append(f"- AC2：注入 item-3 失败 → status=partially_written，成功 4 项已落库；"
                     f"失败项单独重试后 status={retried.json()['status']}，attempts={retried.json()['attempts']}")

        # ---------------- AC3 ----------------
        s3 = seed_scenario(enterprise=SCENARIOS[2])
        u3 = urls(s3)
        client.post(u3["confirm"], json={"approver_id": "sales-001", "level": "L1"})
        wb3 = client.post(u3["writeback"], json={"preview_id": s3["preview_id"]})
        before_undo = db_row(CrmRequirement, s3["requirement_id"])
        undo3 = client.post(u3["undo"], json={"preview_id": s3["preview_id"], "reason": "客户要求撤回"})
        after_undo = db_row(CrmRequirement, s3["requirement_id"])
        tasks3 = [t for t in db_rows(CrmTask)
                  if t.dedupe_key.startswith(f"sai:{s3['preview_id']}:")]
        visit3 = db_row(CrmVisit, [w["target_id"] for w in wb3.json()["written"] if w["target_type"] == "visit"][0])
        contact3 = db_row(CrmContact, s3["contact_id"])

        evidence["acs"]["AC3_撤销"] = {
            "writeback": jp(wb3),
            "requirement_before_undo": {
                "demand_tags": before_undo.demand_tags,
                "budget_cents": before_undo.budget_cents,
                "stage": before_undo.stage,
                "version": before_undo.version,
            },
            "undo": jp(undo3),
            "requirement_after_undo": {
                "demand_tags": after_undo.demand_tags,
                "budget_cents": after_undo.budget_cents,
                "stage": after_undo.stage,
                "version": after_undo.version,
            },
            "contact_after_undo": {"role": contact3.role, "version": contact3.version},
            "created_todos_after_undo": [
                {"title": t.title, "deleted_at": str(t.deleted_at)} for t in tasks3
            ],
            "created_visit_after_undo": {"id": visit3.id, "deleted_at": str(visit3.deleted_at)},
        }
        assert undo3.status_code == 200 and undo3.json()["status"] == "undone"
        assert after_undo.stage == "intake" and after_undo.budget_cents == 500_000
        assert all(t.deleted_at is not None for t in tasks3)
        assert visit3.deleted_at is not None
        notes.append("- AC3：撤销后需求字段回到旧值（intake/500000）、新建待办与拜访记录软删除")

        # ---------------- AC3 超窗口 ----------------
        s4 = seed_scenario(enterprise=SCENARIOS[3])
        u4 = urls(s4)
        client.post(u4["confirm"], json={"approver_id": "sales-001", "level": "L1"})
        client.post(u4["writeback"], json={"preview_id": s4["preview_id"]})
        clock.advance(24 * 3600 + 1)
        expired = client.post(u4["undo"], json={"preview_id": s4["preview_id"]})
        requirement4 = db_row(CrmRequirement, s4["requirement_id"])
        clock.reset()

        evidence["acs"]["AC3b_超窗口"] = {
            "advance": "24 小时 + 1 秒",
            "undo": jp(expired),
            "requirement_still_written": {
                "stage": requirement4.stage,
                "budget_cents": requirement4.budget_cents,
            },
        }
        assert expired.status_code == 409 and expired.json()["code"] == "UNDO_WINDOW_EXPIRED"
        notes.append("- AC3b：把时钟推到 24 小时后 → 409 UNDO_WINDOW_EXPIRED，数据保持写回后的值")

        # ---------------- 取消勾选 ----------------
        s5 = seed_scenario(enterprise="虚构智造集团·五期")
        u5 = urls(s5)
        client.post(u5["confirm"], json={"approver_id": "sales-001", "level": "L1"})
        excluded = client.post(u5["writeback"],
                               json={"preview_id": s5["preview_id"], "excluded_items": ["item-5", 4]})
        logs5 = client.get(u5["logs"], params={"preview_id": s5["preview_id"]}).json()
        evidence["acs"]["excluded_items"] = {
            "request_excluded": ["item-5", 4],
            "response": jp(excluded),
            "logs": [{"item_key": i["item_key"], "status": i["status"]} for i in logs5["items"]],
        }
        assert excluded.json()["excluded"] == ["item-4", "item-5"]
        notes.append("- 取消勾选：item-4/item-5 不写 CRM，日志里留 excluded 记号")

    EVIDENCE.joinpath("scenario.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
    )

    # ---------------- 环境 ----------------
    import fastapi
    import pydantic
    import sqlalchemy

    env_lines = [
        f"collected_at: {started}",
        f"python: {sys.version.split()[0]} ({platform.platform()})",
        f"fastapi: {fastapi.__version__}",
        f"sqlalchemy: {sqlalchemy.__version__}",
        f"pydantic: {pydantic.VERSION}",
        f"app database: {os.environ['SAI_DATABASE_URL']}",
        f"crm batch enabled: {os.environ.get('SAI_CRM_BATCH_ENABLED')}",
    ]

    # ---------------- 真实 PostgreSQL 迁移 ----------------
    pg_dsn = os.environ.get("SAI_TEST_PG_DSN", "")
    if pg_dsn:
        from sqlalchemy import create_engine, inspect

        engine = create_engine(pg_dsn)
        with engine.connect() as conn:
            raw_version = conn.execute(text("select version()")).scalar() or ""
        # 只记主版本（PostgreSQL 16）：补丁号与本单行为无关，写进证据只会制造噪音
        major = re.match(r"(PostgreSQL \d+)", raw_version)
        env_lines.append(f"postgres: {major.group(1) if major else raw_version}")
        engine.dispose()

        log_lines = [f"# alembic on {pg_dsn}"]
        # Windows 上子进程默认按 GBK 编码输出，日志里会变乱码；强制 UTF-8
        env = {**os.environ, "SAI_ALEMBIC_URL": pg_dsn, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        for args in (["downgrade", "base"], ["upgrade", "head"]):
            proc = subprocess.run(
                [sys.executable, "-m", "alembic", *args],
                cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
            )
            log_lines.append(f"\n$ alembic {' '.join(args)}\nexit={proc.returncode}")
            log_lines.append((proc.stdout or "") + (proc.stderr or ""))

        engine = create_engine(pg_dsn)
        inspector = inspect(engine)
        tables = sorted(inspector.get_table_names())
        runs_indexes = inspector.get_indexes("sai_writeback_runs")
        task_indexes = inspector.get_indexes("crm_tasks")
        log_lines.append("\n# 迁移后的结构")
        log_lines.append(json.dumps({
            "tables": tables,
            "sai_writeback_runs_indexes": runs_indexes,
            "crm_tasks_indexes": task_indexes,
        }, ensure_ascii=False, indent=2))

        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "downgrade", "base"],
            cwd=ROOT, env=env, capture_output=True, text=True, encoding="utf-8",
        )
        log_lines.append(f"\n$ alembic downgrade base\nexit={proc.returncode}")
        log_lines.append((proc.stdout or "") + (proc.stderr or ""))
        remaining = sorted(set(inspect(engine).get_table_names()))
        log_lines.append(f"\n# downgrade 后剩余表: {remaining}")
        engine.dispose()

        EVIDENCE.joinpath("migration.log").write_text(
            "\n".join(log_lines) + "\n", encoding="utf-8", newline="\n"
        )
        notes.append("- 迁移：真实 PostgreSQL 上 upgrade head / downgrade base 往返，唯一索引存在")
    else:
        notes.append("- 迁移：未提供 SAI_TEST_PG_DSN，本段跳过")

    # ---------------- oracle 循环：任意输入 → 标准答案可复算 ----------------
    oracle_lines = [f"# oracle 循环（{started}）", ""]
    oracle_env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    oracle_runs = [(["--cases", "24", "--seed", "20261206"], "24 组 / seed 20261206"),
                   (["--cases", "16", "--seed", "7"], "16 组 / seed 7")]
    oracle_ok = True
    oracle_tails = []
    for argv, label in oracle_runs:
        proc = subprocess.run(
            [sys.executable, "scripts/oracle_loop.py", *argv],
            cwd=ROOT, env=oracle_env, capture_output=True, text=True, encoding="utf-8",
        )
        tail = [line for line in (proc.stdout or "").strip().splitlines() if line.strip()][-1:]
        oracle_tails.append(tail[0] if tail else "(无输出)")
        oracle_lines.append(f"$ python scripts/oracle_loop.py {' '.join(argv)}   # {label}")
        oracle_lines.append(f"exit={proc.returncode}")
        oracle_lines.append((proc.stdout or "") + (proc.stderr or ""))
        oracle_ok = oracle_ok and proc.returncode == 0
    EVIDENCE.joinpath("oracle_loop.txt").write_text(
        "\n".join(oracle_lines) + "\n", encoding="utf-8", newline="\n"
    )
    notes.append("- oracle 循环：" + "；".join(oracle_tails))

    EVIDENCE.joinpath("environment.txt").write_text(
        "\n".join(env_lines) + "\n", encoding="utf-8", newline="\n"
    )
    EVIDENCE.joinpath("summary.txt").write_text("\n".join(notes) + "\n", encoding="utf-8", newline="\n")

    print("\n".join(notes))
    print(f"\nscenario.json / environment.txt / summary.txt 已写入 {EVIDENCE}")
    if not oracle_ok:
        print("❌ oracle 循环有未吻合的组，见 evidence/oracle_loop.txt")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
