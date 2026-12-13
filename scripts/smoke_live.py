#!/usr/bin/env python
"""对着一个已经跑起来的服务做一遍真 HTTP 冒烟。

覆盖范围（如实标注）：

- AC4 + AC1：未确认 409 → confirm → 写回 → 再提交两次都是幂等重放，CRM 桩收单 1 组；
- AC2：注入 item-3 失败 → partially_written → 只重试 item-3 → written_back；
- AC3：撤销后 update 字段回到旧值（用 GET /api/crm/requirements/{id} 读回核对）；
- AC3b（超 24 小时 409）**走不到**：要把时钟推过窗口就得在服务进程里改时钟，
  真 HTTP 做不到，由 `tests/test_undo.py::test_undo_after_24_hours_returns_409` 覆盖。

用法（--seed 需要 `seed_demo.py --count 3` 生成的数组；只给一组时 AC2/AC3 自动跳过）：

    python scripts/seed_demo.py --count 3 --out var/seed.json
    uvicorn app.main:app --port 8123 &
    python scripts/smoke_live.py --base-url http://127.0.0.1:8123 --seed var/seed.json

输出写到 evidence/live_smoke.txt（UTF-8、LF）。全程只发 HTTP，不直连数据库。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evidence" / "live_smoke.txt"


def show(title: str, value) -> str:
    return f"\n## {title}\n{json.dumps(value, ensure_ascii=False, indent=2)}\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--seed", required=True, help="seed_demo.py 输出的 JSON 文件")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()

    raw = json.loads(Path(args.seed).read_text(encoding="utf-8"))
    seeds = raw if isinstance(raw, list) else [raw]
    base = args.base_url.rstrip("/")
    lines: list[str] = [f"# 真 HTTP 冒烟（{datetime.now(timezone.utc).isoformat(timespec='seconds')}）",
                        f"base_url = {base}",
                        f"seed_scenarios = {len(seeds)}"]

    def wb_path(seed: dict) -> str:
        return f"/api/sai/visits/{seed['visit_id']}/minutes/{seed['task_id']}/writeback"

    with httpx.Client(base_url=base, timeout=20.0, trust_env=False) as client:
        health = client.get("/healthz")
        lines.append(show("GET /healthz", health.json()))
        assert health.status_code == 200

        # ---------------- AC4 + AC1 ----------------
        seed = seeds[0]
        visit, task, preview = seed["visit_id"], seed["task_id"], seed["preview_id"]
        lines += [f"visit_id = {visit}", f"task_id = {task}", f"preview_id = {preview}"]

        denied = client.post(wb_path(seed), json={"preview_id": preview})
        lines.append(show("AC4 未确认直接写回", {"status": denied.status_code, "body": denied.json()}))
        assert denied.status_code == 409 and denied.json()["code"] == "REVIEW_REQUIRED"

        confirmed = client.post(f"/api/sai/previews/{preview}/confirm",
                                json={"approver_id": "sales-001", "level": "L1"})
        lines.append(show("POST /previews/{id}/confirm", confirmed.json()))
        assert confirmed.status_code == 200

        first = client.post(wb_path(seed), json={"preview_id": preview, "excluded_items": []})
        lines.append(show("AC1 首次写回", {"status": first.status_code, "body": first.json()}))
        assert first.status_code == 200 and first.json()["status"] == "written_back"

        second = client.post(wb_path(seed), json={"preview_id": preview})
        third = client.post(wb_path(seed), json={"preview_id": preview})
        lines.append(show("AC1 第二次提交", {
            "status": second.status_code,
            "replay_header": second.headers.get("X-Idempotent-Replay"),
            "replayed": second.json().get("replayed"),
            "written_equals_first": second.json()["written"] == first.json()["written"],
        }))
        lines.append(show("AC1 第三次提交", {"status": third.status_code,
                                            "replayed": third.json().get("replayed")}))
        assert second.status_code == third.status_code == 200
        assert second.headers.get("X-Idempotent-Replay") == "true"

        requests = client.get("/api/crm/_control/requests").json()
        lines.append(show("AC1 CRM 桩收单记录", requests))
        assert requests["count"] == 1, requests
        assert requests["requests"][0]["item_count"] == 5

        task_logs = client.get(
            f"/api/sai/visits/{visit}/minutes/{task}/writeback/logs",
            params={"preview_id": preview},
        ).json()
        lines.append(show("逐项日志", [
            {"item_key": item["item_key"], "operation": item["operation"],
             "status": item["status"], "target_id": item["target_id"]}
            for item in task_logs["items"]
        ]))
        assert all(item["status"] == "succeeded" for item in task_logs["items"])
        lines.append(show("任务状态", {"task_status": task_logs["task_status"]}))

        if len(seeds) < 3:
            lines.append(show("AC2 / AC3 跳过", {"reason": f"seed 只给了 {len(seeds)} 组，"
                                                           "需要 3 组（seed_demo.py --count 3）"}))
        else:
            # ---------------- AC2：第 3 项失败 → 部分写回 → 只重试失败项 ----------------
            seed2 = seeds[1]
            preview2 = seed2["preview_id"]
            client.post(f"/api/sai/previews/{preview2}/confirm",
                        json={"approver_id": "sales-001", "level": "L1"})
            injected = client.post("/api/crm/_control/faults", json={
                "item_key": "item-3", "code": "CRM_VALIDATION_FAILED",
                "message": "待办缺少责任人 userId",
            })
            lines.append(show("AC2 注入 item-3 失败", injected.json()))

            partial = client.post(wb_path(seed2), json={"preview_id": preview2})
            partial_body = partial.json()
            lines.append(show("AC2 部分写回", {
                "status": partial.status_code,
                "run_status": partial_body.get("status"),
                "counts": partial_body.get("counts"),
                "written": [w["item_key"] for w in partial_body.get("written", [])],
                "failed": partial_body.get("failed"),
            }))
            assert partial.status_code == 200
            assert partial_body["status"] == "partially_written"
            assert [w["item_key"] for w in partial_body["written"]] == ["item-1", "item-2", "item-4", "item-5"]
            assert [f["item_key"] for f in partial_body["failed"]] == ["item-3"]

            client.delete("/api/crm/_control/faults")
            retried = client.post(wb_path(seed2) + "/retry",
                                  json={"preview_id": preview2, "item_keys": ["item-3"]})
            retried_body = retried.json()
            lines.append(show("AC2 只重试 item-3", {
                "status": retried.status_code,
                "run_status": retried_body.get("status"),
                "attempts": retried_body.get("attempts"),
                "failed": retried_body.get("failed"),
                "retried": retried_body.get("retried"),
            }))
            assert retried.status_code == 200
            assert retried_body["status"] == "written_back"
            assert retried_body["attempts"] == 2 and retried_body["failed"] == []

            requests2 = client.get("/api/crm/_control/requests").json()
            lines.append(show("AC2 CRM 收单（最新在最前）", {
                "count": requests2["count"],
                "latest": requests2["requests"][0]["item_keys"],
            }))
            assert requests2["requests"][0]["item_keys"] == ["item-3"]

            # ---------------- AC3：24 小时内撤销 → update 回到旧值 ----------------
            seed3 = seeds[2]
            preview3 = seed3["preview_id"]
            requirement_url = f"/api/crm/requirements/{seed3['requirement_id']}"
            client.post(f"/api/sai/previews/{preview3}/confirm",
                        json={"approver_id": "sales-001", "level": "L1"})
            written3 = client.post(wb_path(seed3), json={"preview_id": preview3})
            assert written3.status_code == 200 and written3.json()["status"] == "written_back"
            before_undo = client.get(requirement_url).json()
            lines.append(show("AC3 撤销前需求", {
                "stage": before_undo["stage"],
                "budget_cents": before_undo["budget_cents"],
                "version": before_undo["version"],
            }))

            undone = client.post(wb_path(seed3) + "/undo",
                                 json={"preview_id": preview3, "reason": "live smoke"})
            undone_body = undone.json()
            after_undo = client.get(requirement_url).json()
            lines.append(show("AC3 撤销", {
                "status": undone.status_code,
                "run_status": undone_body.get("status"),
                "counts": undone_body.get("counts"),
                "reverted": [item["item_key"] for item in undone_body.get("reverted", [])],
            }))
            lines.append(show("AC3 撤销后需求", {
                "stage": after_undo["stage"],
                "budget_cents": after_undo["budget_cents"],
                "demand_tags": after_undo["demand_tags"],
                "version": after_undo["version"],
            }))
            assert undone.status_code == 200 and undone_body["status"] == "undone"
            assert after_undo["stage"] == "intake" and after_undo["budget_cents"] == 500_000
            assert after_undo["version"] == before_undo["version"] + 1

            # 撤销后同一 preview_id 不能再写回（需重新生成预览）
            after_undo_writeback = client.post(wb_path(seed3), json={"preview_id": preview3})
            lines.append(show("AC3 撤销后再次写回", {
                "status": after_undo_writeback.status_code,
                "body": after_undo_writeback.json(),
            }))
            assert after_undo_writeback.status_code == 409
            assert after_undo_writeback.json()["code"] == "PREVIEW_ALREADY_UNDONE"

            lines.append(show("AC3b 说明", {
                "covered_by": "tests/test_undo.py::test_undo_after_24_hours_returns_409",
                "why_not_here": "超窗口需要在服务进程里把时钟推过 24 小时，真 HTTP 冒烟做不到",
            }))

    body = "\n".join(lines) + "\n"
    Path(args.out).write_text(body, encoding="utf-8", newline="\n")
    print(f"live smoke ok -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
