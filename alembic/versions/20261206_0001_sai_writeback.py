"""纪要写回 / 撤销：11 张表

Revision ID: 20261206_0001
Revises:
Create Date: 2026-12-06 04:10:00
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261206_0001"
down_revision = None
branch_labels = None
depends_on = None

JSONB = postgresql.JSONB(astext_type=sa.Text())


def _audit() -> list[sa.Column]:
    return [
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), nullable=False, server_default="org-demo"),
        sa.Column("site_id", sa.String(36), nullable=False, server_default="site-demo"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_by", sa.String(64), nullable=False, server_default="system"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "sai_visits",
        *_audit(),
        sa.Column("enterprise_name", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("visited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="recorded"),
    )
    op.create_index("ix_sai_visits_org_id", "sai_visits", ["org_id"])
    op.create_index("ix_sai_visits_site_id", "sai_visits", ["site_id"])
    op.create_index("ix_sai_visits_owner_id", "sai_visits", ["owner_id"])

    op.create_table(
        "sai_minutes_tasks",
        *_audit(),
        sa.Column("visit_id", sa.String(36), sa.ForeignKey("sai_visits.id"), nullable=False),
        sa.Column("title", sa.String(200), nullable=False, server_default="拜访纪要"),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="previewed"),
        sa.Column("preview_id", sa.String(36), nullable=True),
    )
    op.create_index("ix_sai_minutes_tasks_org_id", "sai_minutes_tasks", ["org_id"])
    op.create_index("ix_sai_minutes_tasks_site_id", "sai_minutes_tasks", ["site_id"])
    op.create_index("ix_sai_minutes_tasks_visit_id", "sai_minutes_tasks", ["visit_id"])
    op.create_index("ix_sai_minutes_tasks_preview_id", "sai_minutes_tasks", ["preview_id"])

    op.create_table(
        "sai_minutes_previews",
        *_audit(),
        sa.Column("task_id", sa.String(36), sa.ForeignKey("sai_minutes_tasks.id"), nullable=False),
        sa.Column("items", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("content_hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending_review"),
    )
    op.create_index("ix_sai_minutes_previews_org_id", "sai_minutes_previews", ["org_id"])
    op.create_index("ix_sai_minutes_previews_site_id", "sai_minutes_previews", ["site_id"])
    op.create_index("ix_sai_minutes_previews_task_id", "sai_minutes_previews", ["task_id"])

    op.create_table(
        "sai_review_approvals",
        *_audit(),
        sa.Column("preview_id", sa.String(36), sa.ForeignKey("sai_minutes_previews.id"), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("level", sa.String(8), nullable=False, server_default="L1"),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("approver_id", sa.String(64), nullable=True),
        sa.Column("note", sa.String(500), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sai_review_approvals_org_id", "sai_review_approvals", ["org_id"])
    op.create_index("ix_sai_review_approvals_site_id", "sai_review_approvals", ["site_id"])
    op.create_index("ix_sai_review_approvals_preview_id", "sai_review_approvals", ["preview_id"])
    op.create_index("ix_sai_review_approvals_task_id", "sai_review_approvals", ["task_id"])
    op.create_index(
        "uq_sai_review_preview_level", "sai_review_approvals", ["preview_id", "level"], unique=True
    )

    op.create_table(
        "sai_writeback_runs",
        *_audit(),
        sa.Column("preview_id", sa.String(36), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("visit_id", sa.String(36), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="writing"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("total_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("succeeded_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("excluded_items", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("batch_mode", sa.String(16), nullable=False, server_default="batch"),
        sa.Column("response", JSONB, nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("undo_deadline", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_sai_writeback_runs_org_id", "sai_writeback_runs", ["org_id"])
    op.create_index("ix_sai_writeback_runs_site_id", "sai_writeback_runs", ["site_id"])
    # 幂等的落点：一个预览只能有一条执行记录
    op.create_index("ix_sai_writeback_runs_preview_id", "sai_writeback_runs", ["preview_id"], unique=True)
    op.create_index("ix_sai_writeback_runs_task_id", "sai_writeback_runs", ["task_id"])
    op.create_index("ix_sai_writeback_runs_visit_id", "sai_writeback_runs", ["visit_id"])

    op.create_table(
        "sai_writeback_logs",
        *_audit(),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("sai_writeback_runs.id"), nullable=False),
        sa.Column("preview_id", sa.String(36), nullable=False),
        sa.Column("task_id", sa.String(36), nullable=False),
        sa.Column("item_key", sa.String(64), nullable=False),
        sa.Column("item_index", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("target_type", sa.String(24), nullable=False),
        sa.Column("target_id", sa.String(36), nullable=True),
        sa.Column("before", JSONB, nullable=True),
        sa.Column("after", JSONB, nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(500), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_object", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("undone", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("undone_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("undo_outcome", sa.String(24), nullable=True),
        sa.Column("undo_note", sa.String(500), nullable=True),
    )
    op.create_index("ix_sai_writeback_logs_org_id", "sai_writeback_logs", ["org_id"])
    op.create_index("ix_sai_writeback_logs_site_id", "sai_writeback_logs", ["site_id"])
    op.create_index("ix_sai_writeback_logs_run_id", "sai_writeback_logs", ["run_id"])
    op.create_index("ix_sai_writeback_logs_preview_id", "sai_writeback_logs", ["preview_id"])
    op.create_index("ix_sai_writeback_logs_task_id", "sai_writeback_logs", ["task_id"])
    op.create_index("ix_sai_writeback_logs_target_id", "sai_writeback_logs", ["target_id"])
    op.create_index("ix_sai_logs_run_item_attempt", "sai_writeback_logs", ["run_id", "item_key", "attempt"])

    op.create_table(
        "crm_visits",
        *_audit(),
        sa.Column("enterprise_name", sa.String(128), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("visited_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(64), nullable=False, server_default="system"),
    )
    op.create_index("ix_crm_visits_org_id", "crm_visits", ["org_id"])
    op.create_index("ix_crm_visits_site_id", "crm_visits", ["site_id"])

    op.create_table(
        "crm_requirements",
        *_audit(),
        sa.Column("enterprise_name", sa.String(128), nullable=False),
        sa.Column("demand_tags", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("budget_cents", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("stage", sa.String(32), nullable=False, server_default="intake"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(64), nullable=False, server_default="system"),
    )
    op.create_index("ix_crm_requirements_org_id", "crm_requirements", ["org_id"])
    op.create_index("ix_crm_requirements_site_id", "crm_requirements", ["site_id"])

    op.create_table(
        "crm_tasks",
        *_audit(),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("owner_id", sa.String(64), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dedupe_key", sa.String(128), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="open"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(64), nullable=False, server_default="system"),
    )
    op.create_index("ix_crm_tasks_org_id", "crm_tasks", ["org_id"])
    op.create_index("ix_crm_tasks_site_id", "crm_tasks", ["site_id"])
    op.create_index("ix_crm_tasks_dedupe_key", "crm_tasks", ["dedupe_key"], unique=True)

    op.create_table(
        "crm_contacts",
        *_audit(),
        sa.Column("enterprise_name", sa.String(128), nullable=False),
        sa.Column("name", sa.String(64), nullable=False),
        sa.Column("title", sa.String(64), nullable=True),
        sa.Column("role", sa.String(32), nullable=False, server_default="other"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("updated_by", sa.String(64), nullable=False, server_default="system"),
        sa.UniqueConstraint("org_id", "enterprise_name", "name", name="uq_crm_contact_org_name"),
    )
    op.create_index("ix_crm_contacts_org_id", "crm_contacts", ["org_id"])
    op.create_index("ix_crm_contacts_site_id", "crm_contacts", ["site_id"])

    op.create_table(
        "crm_request_logs",
        *_audit(),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ok_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("item_keys", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("http_path", sa.String(120), nullable=False, server_default=""),
    )
    op.create_index("ix_crm_request_logs_org_id", "crm_request_logs", ["org_id"])
    op.create_index("ix_crm_request_logs_site_id", "crm_request_logs", ["site_id"])


def downgrade() -> None:
    for table in (
        "crm_request_logs",
        "crm_contacts",
        "crm_tasks",
        "crm_requirements",
        "crm_visits",
        "sai_writeback_logs",
        "sai_writeback_runs",
        "sai_review_approvals",
        "sai_minutes_previews",
        "sai_minutes_tasks",
        "sai_visits",
    ):
        op.drop_table(table)
