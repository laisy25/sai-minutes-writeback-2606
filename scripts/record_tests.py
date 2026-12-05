#!/usr/bin/env python
"""跑一遍 pytest 并把完整输出写进 evidence/tests.txt（UTF-8、LF）。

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


def main() -> int:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    cmd = [sys.executable, "-m", "pytest"]
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env)
    output = (proc.stdout or "") + (proc.stderr or "")

    header = "\n".join(
        [
            "# 测试证据",
            f"collected_at: {started}",
            f"command: {' '.join(cmd)}",
            f"exit_code: {proc.returncode}",
            f"postgres_dsn_set: {bool(os.environ.get('SAI_TEST_PG_DSN'))}",
            "",
        ]
    )
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(header + output, encoding="utf-8", newline="\n")

    tail = [line for line in output.strip().splitlines() if line.strip()][-1:]
    print(f"exit_code={proc.returncode}")
    print(tail[0] if tail else "(no output)")
    print(f"written: {OUT}")
    return 0 if proc.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
