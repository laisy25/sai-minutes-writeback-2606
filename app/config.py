"""运行配置。除默认值外一切来自环境变量，代码里不落任何密钥或真实地址。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    if not raw:
        return default
    return int(raw)


def _env_flag(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str
    # CRM 写接口桩的基地址。留空时走进程内桩（同一份桩代码，同样落库、同样计数）。
    crm_base_url: str
    crm_timeout_seconds: float
    # CRM 是否提供批量事务接口；桩默认具备，可用环境变量关掉以验证逐项提交路径。
    crm_batch_enabled: bool
    undo_window_hours: int
    review_level: str


def get_settings() -> Settings:
    return Settings(
        # 统一 PostgreSQL 16；地址/口令只从环境变量来，代码里不留默认地址
        database_url=_env("SAI_DATABASE_URL"),
        crm_base_url=_env("SAI_CRM_BASE_URL"),
        crm_timeout_seconds=float(_env("SAI_CRM_TIMEOUT_SECONDS", "10")),
        crm_batch_enabled=_env_flag("SAI_CRM_BATCH_ENABLED", True),
        undo_window_hours=_env_int("SAI_UNDO_WINDOW_HOURS", 24),
        review_level=_env("SAI_REVIEW_LEVEL", "L1"),
    )
