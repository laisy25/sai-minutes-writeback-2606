#!/usr/bin/env python
"""对着一个已经跑起来的服务做一遍真 HTTP 冒烟：四条验收各走一次。

    python scripts/seed_demo.py > var/seed.json              # 先落一份数据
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
GATE_DSN = None


def show(title: str, value) -> str:
    return f"\n## {title}\n{json.dumps(value, ensure_ascii=False, indent=2)}\n"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--seed", required=True, help="seed_demo.py 输出的 JSON 文件")
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args()

    seed = json.loads(Path(args.seed).read_text(encoding="utf-8"))
    base = args.base_url.rstrip("/")
    visit, task, preview = seed["visit_id"], seed["task_id"], seed["preview_id"]
    wb_path = f"/api/sai/visits/{visit}/minutes/{task}/writeback"
    lines: list[str] = [
        f"# 真 HTTP 冒烟（{datetime.now(timezone.utc).isoformat(timespec='seconds')}）",
        f"base_url = {base}",
        f"visit_id = {visit}",
        f"task_id = {task}",
        f"preview_id = {preview}",
    ]

    with httpx.Client(base_url=base, timeout=20.0, trust_env=False) as client:
        health = client.get("/healthz")
        lines.append(show("GET /healthz", health.json()))
        assert health.status_code == 200

        # AC4：没有复核确认 → 409 REVIEW_REQUIRED
        denied = client.post(wb_path, json={"preview_id": preview})
        lines.append(show("AC4 未确认直接写回", {"status": denied.status_code, "body": denied.json()}))
        assert denied.status_code == 409 and denied.json()["code"] == "REVIEW_REQUIRED"

        # L1 本人确认
        confirmed = client.post(f"/api/sai/previews/{preview}/confirm",
                                json={"approver_id": "sales-001", "level": "L1"})
        lines.append(show("POST /previews/{id}/confirm", confirmed.json()))
        assert confirmed.status_code == 200

        # AC1：首次写回
        first = client.post(wb_path, json={"preview_id": preview, "excluded_items": []})
        lines.append(show("AC1 首次写回", {"status": first.status_code, "body": first.json()}))
        assert first.status_code == 200 and first.json()["status"] == "written_back"

        # AC1：同一 preview_id 再来两次
        second = client.post(wb_path, json={"preview_id": preview})
        third = client.post(wb_path, json={"preview_id": preview})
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

        logs = client.get(f"/api/sai/visits/{visit}/minutes/{task}/writeback/logs",
                          params={"preview_id": preview}).json()
        lines.append(show("逐项日志", [
            {"item_key": item["item_key"], "operation": item["operation"],
             "status": item["status"], "target_id": item["target_id"]}
            for item in logs["items"]
        ]))
        assert all(item["status"] == "succeeded" for item in logs["items"])

        # AC4 补充：确认之后才能写回这条路径确实走了复核记录
        lines.append(show("任务状态", {"task_status": logs["task_status"]}))

    body = "\n".join(lines) + "\n"
    Path(args.out).write_text(body, encoding="utf-8", newline="\n")
    print(f"live smoke ok -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
