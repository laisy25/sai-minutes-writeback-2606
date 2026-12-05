"""数据模型。

业务表统一带 id(UUID 字符串)、org_id、site_id、created_at、created_by、updated_at、deleted_at。
金额一律以「分」存整数。CRM 对象另带 version / updated_by，撤销时用来识别「已被他人修改」。
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app import clock

# PG 上用 JSONB，SQLite 上退化为 JSON，两边 DDL 都是可读的
JsonType = JSON().with_variant(postgresql.JSONB(), "postgresql")


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    org_id: Mapped[str] = mapped_column(String(36), nullable=False, default="org-demo", index=True)
    site_id: Mapped[str] = mapped_column(String(36), nullable=False, default="site-demo", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=clock.now, nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=clock.now, onupdate=clock.now, nullable=False
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SaiVisit(TimestampMixin, Base):
    """拜访记录（业务员一次上门）。本单的写回挂在它下面。"""

    __tablename__ = "sai_visits"

    enterprise_name: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    visited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="recorded")


class SaiMinutesTask(TimestampMixin, Base):
    """纪要 AI 任务。写回成功后状态置 written_back。"""

    __tablename__ = "sai_minutes_tasks"

    visit_id: Mapped[str] = mapped_column(String(36), ForeignKey("sai_visits.id"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(200), nullable=False, default="拜访纪要")
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="previewed")
    preview_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)


class SaiMinutesPreview(TimestampMixin, Base):
    """写回预览快照：AI 抽取出的待写回条目，业务员在预览里可以取消勾选。"""

    __tablename__ = "sai_minutes_previews"

    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("sai_minutes_tasks.id"), nullable=False, index=True)
    items: Mapped[list] = mapped_column(JsonType, nullable=False, default=list)
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_review")


class SaiReviewApproval(TimestampMixin, Base):
    """复核队列审批记录（S5-GW 依赖，本单用同库表桩住）。

    L1：业务员在预览页点「确认并写回」即调用复核队列审批接口完成本人确认；
    L2 需要主管审批，本单只读判断，不实现审批 UI。
    """

    __tablename__ = "sai_review_approvals"

    preview_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("sai_minutes_previews.id"), nullable=False, index=True
    )
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    level: Mapped[str] = mapped_column(String(8), nullable=False, default="L1")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    approver_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("uq_sai_review_preview_level", "preview_id", "level", unique=True),)


class SaiWritebackRun(TimestampMixin, Base):
    """一次写回执行。preview_id 唯一 —— 幂等的落点。"""

    __tablename__ = "sai_writeback_runs"

    preview_id: Mapped[str] = mapped_column(String(36), nullable=False, unique=True, index=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    visit_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="writing")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    total_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    succeeded_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    excluded_items: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    batch_mode: Mapped[str] = mapped_column(String(16), nullable=False, default="batch")
    response: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=clock.now, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    undo_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class SaiWritebackLog(TimestampMixin, Base):
    """逐项写回日志：撤销就是照这张表反向执行。"""

    __tablename__ = "sai_writeback_logs"

    run_id: Mapped[str] = mapped_column(String(36), ForeignKey("sai_writeback_runs.id"), nullable=False, index=True)
    preview_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    task_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    item_key: Mapped[str] = mapped_column(String(64), nullable=False)
    item_index: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(36), nullable=True, index=True)
    before: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    after: Mapped[dict | None] = mapped_column(JsonType, nullable=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_object: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    undone: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 撤销结果：reverted（已回退/已软删）或 skipped_conflict（已被他人改过，跳过）
    undo_outcome: Mapped[str | None] = mapped_column(String(24), nullable=True)
    undo_note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    __table_args__ = (Index("ix_sai_logs_run_item_attempt", "run_id", "item_key", "attempt"),)


# --------------------------------------------------------------------------- CRM 桩
# 下面四张表是 S2-CRM 核心对象的接口桩：只保留本单会读写的字段。


class CrmVisit(TimestampMixin, Base):
    __tablename__ = "crm_visits"

    enterprise_name: Mapped[str] = mapped_column(String(128), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    visited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")


class CrmRequirement(TimestampMixin, Base):
    __tablename__ = "crm_requirements"

    enterprise_name: Mapped[str] = mapped_column(String(128), nullable=False)
    demand_tags: Mapped[list] = mapped_column(JsonType, nullable=False, default=list)
    budget_cents: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="intake")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")


class CrmTask(TimestampMixin, Base):
    """CRM 待办。dedupe_key 唯一 —— 幂等重复提交不会建出第二条待办。"""

    __tablename__ = "crm_tasks"

    title: Mapped[str] = mapped_column(String(200), nullable=False)
    owner_id: Mapped[str] = mapped_column(String(64), nullable=False)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True, index=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")


class CrmContact(TimestampMixin, Base):
    __tablename__ = "crm_contacts"

    enterprise_name: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str | None] = mapped_column(String(64), nullable=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, default="other")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False, default="system")

    __table_args__ = (UniqueConstraint("org_id", "enterprise_name", "name", name="uq_crm_contact_org_name"),)


class CrmRequestLog(TimestampMixin, Base):
    """桩侧的收单记录：证明「同一 preview_id 提交两次，CRM 只收到一组请求」。"""

    __tablename__ = "crm_request_logs"

    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # batch / single
    item_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    ok_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    item_keys: Mapped[list] = mapped_column(JsonType, nullable=False, default=list)
    http_path: Mapped[str] = mapped_column(String(120), nullable=False, default="")
