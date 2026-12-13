#!/usr/bin/env python
"""生成演示数据，把 id 写成 JSON（demo / 联调 / 冒烟用）。

数据落在 PostgreSQL 16 上（与生产同一个库）：

    export SAI_DATABASE_URL=postgresql+psycopg://postgres@127.0.0.1:5432/sai
    python scripts/seed_demo.py --out var/seed.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault(
    "SAI_DATABASE_URL", "postgresql+psycopg://postgres@127.0.0.1:5432/sai"
)
if not os.environ["SAI_DATABASE_URL"].startswith("postgresql"):
    raise SystemExit("本单只支持 PostgreSQL 16：SAI_DATABASE_URL 必须以 postgresql 开头")

from app.db import create_all  # noqa: E402
from app.services.demo_data import seed_scenario  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="", help="写到文件（UTF-8）；不填则打到 stdout")
    args = parser.parse_args()

    create_all()
    enterprise = os.environ.get("SAI_DEMO_ENTERPRISE", "虚构智造集团")
    data = seed_scenario(enterprise=enterprise)
    data.pop("items", None)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"

    if args.out:
        path = Path(args.out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload, encoding="utf-8", newline="\n")
        print(f"seed written: {path}")
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
