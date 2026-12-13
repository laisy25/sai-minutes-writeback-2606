"""统一时钟。

24 小时撤销窗口、幂等重放的时间戳都从这里取，测试才能把时间推到窗口之外，
而不必去改数据库里的 created_at。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

_offset = timedelta(0)


def now() -> datetime:
    return datetime.now(timezone.utc) + _offset


def advance(seconds: float) -> datetime:
    """把测试时钟往前推（只影响本进程，生产不调用）。"""
    global _offset
    _offset += timedelta(seconds=seconds)
    return now()


def reset() -> None:
    global _offset
    _offset = timedelta(0)


def as_aware(value: datetime | None) -> datetime | None:
    """PostgreSQL 的 timestamptz 读回来带时区；万一拿到 naive 也统一按 UTC 解释。"""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso(value: datetime | None) -> str | None:
    aware = as_aware(value)
    return None if aware is None else aware.isoformat(timespec="seconds")
