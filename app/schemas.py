"""请求 / 响应模型。"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

Operation = Literal["create_visit", "update_requirement", "create_task", "update_contact_role"]


class WritebackRequest(BaseModel):
    preview_id: str = Field(min_length=1, max_length=64)
    # 业务员在预览里取消勾选的条目：item_key（如 "item-3"）或 1 起的序号，两种都收
    excluded_items: list[str | int] = Field(default_factory=list)


class RetryRequest(BaseModel):
    preview_id: str = Field(min_length=1, max_length=64)
    item_keys: list[str] = Field(min_length=1)
    actor_id: str | None = None


class UndoRequest(BaseModel):
    preview_id: str | None = None
    reason: str | None = Field(default=None, max_length=200)
    actor_id: str | None = None


class ConfirmRequest(BaseModel):
    """L1 下业务员的「确认并写回」= 调复核队列审批接口完成本人确认。"""

    approver_id: str = Field(min_length=1, max_length=64)
    level: Literal["L1", "L2"] = "L1"
    note: str | None = Field(default=None, max_length=500)


class CrmItem(BaseModel):
    item_key: str
    operation: Operation
    target_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    dedupe_key: str | None = None
    actor_id: str = "system"
    # 多租户必需：HTTP 传输和进程内传输要带同一组 org/site，否则换真 CRM 会跨租户写错地方
    org_id: str = "org-demo"
    site_id: str = "site-demo"


class CrmBatchRequest(BaseModel):
    items: list[CrmItem]


class CrmSingleRequest(BaseModel):
    item_key: str = "single"
    idempotency_key: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    actor_id: str = "system"
    org_id: str = "org-demo"
    site_id: str = "site-demo"


class FaultRequest(BaseModel):
    """测试与演示用：让指定 item_key 的 CRM 写操作失败。"""

    item_key: str
    code: str = "CRM_VALIDATION_FAILED"
    message: str = "字段校验失败"
