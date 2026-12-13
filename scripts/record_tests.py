#!/usr/bin/env python
"""跑一遍 pytest（真实 PostgreSQL 16）并把完整输出写进 evidence/tests.txt。

    export SAI_TEST_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai_behave
    export SAI_TEST_PG_DSN=postgresql+psycopg://postgres@127.0.0.1:5432/sai_migrate
    python scripts/record_tests.py
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "evidence" / "tests.txt"


def pg_version(dsn: str) -> str:
    try:
        from sqlalchemy import create_engine, text

        engine = create_engine(dsn)
        try:
            with engine.connect() as conn:
                return str(conn.execute(text("select version()")).scalar() or "")
        finally:
            engine.dispose()
    except Exception as exc:  # pragma: no cover - 连不上就如实记下来
        return f"(无法连接：{exc.__class__.__name__}: {exc})"


def main() -> int:
    for name in ("SAI_TEST_DATABASE_URL", "SAI_TEST_PG_DSN"):
        if not os.environ.get(name):
            print(f"缺少 {name}：本单统一 PostgreSQL 16，见 README")
            return 2

    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable, "-m", "pytest"]
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    output = (proc.stdout or "") + (proc.stderr or "")

    header = "\n".join(
        [
            "# 测试证据（PostgreSQL 16 真跑）",
            f"collected_at: {started}",
            f"command: {' '.join(cmd)}",
            f"exit_code: {proc.returncode}",
            f"python: {sys.version.split()[0]}",
            f"behavior_dsn: {os.environ['SAI_TEST_DATABASE_URL']}",
            f"migration_dsn: {os.environ['SAI_TEST_PG_DSN']}",
            "",
        ]
    )
    # 把两个库的 server_version 也钉进证据：证明用例跑在真正的 PostgreSQL 16 上
    versions = [
        f"behavior_server: {pg_version(os.environ['SAI_TEST_DATABASE_URL'])}",
        f"migration_server: {pg_version(os.environ['SAI_TEST_PG_DSN'])}",
        "",
    ]
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(header + "\n".join(versions) + output, encoding="utf-8", newline="\n")

    tail = [line for line in output.strip().splitlines() if line.strip()][-1:]
    print(f"exit_code={proc.returncode}")
    print(tail[0] if tail else "(no output)")
    print(f"written: {OUT}")
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
