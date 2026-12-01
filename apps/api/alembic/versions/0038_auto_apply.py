"""Auto-apply agent: extend application_run (from 0023) + site credentials
and site skills.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-01

Idempotent.
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0038"
down_revision: Union[str, None] = "0037"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_RUN_COLUMNS = (
    ("user_answer", sa.Text(), None),
    ("apply_url", sa.String(2048), None),
    ("instructions", sa.Text(), None),
    ("auto_submit", sa.Boolean(), sa.false()),
    ("model", sa.String(128), None),
    ("agent_token_hash", sa.String(64), None),
    ("result", sa.JSON(), None),
)


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    if "application_run" in tables:
        have = {c["name"] for c in insp.get_columns("application_run")}
        for name, type_, default in _RUN_COLUMNS:
            if name not in have:
                op.add_column(
                    "application_run",
                    sa.Column(name, type_, nullable=default is None, server_default=default),
                )
        if "ix_application_run_agent_token_hash" not in {i["name"] for i in insp.get_indexes("application_run")}:
            op.create_index("ix_application_run_agent_token_hash", "application_run", ["agent_token_hash"])
    if "site_credentials" not in tables:
        op.create_table(
            "site_credentials",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("domain", sa.String(255), nullable=False),
            sa.Column("label", sa.String(255), nullable=False),
            sa.Column("username", sa.String(255), nullable=True),
            sa.Column("encrypted_password", sa.Text(), nullable=True),
            sa.Column("encrypted_totp", sa.Text(), nullable=True),
            sa.Column("notes", sa.Text(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_site_credentials_user_id", "site_credentials", ["user_id"])
        op.create_index("ix_site_credentials_domain", "site_credentials", ["domain"])
    if "site_skills" not in tables:
        op.create_table(
            "site_skills",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("domain", sa.String(255), nullable=False),
            sa.Column("content_md", sa.Text(), nullable=False),
            sa.Column("updated_by", sa.String(16), nullable=False, server_default="agent"),
            sa.Column("runs_used", sa.BigInteger(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
            sa.UniqueConstraint("user_id", "domain", name="uq_site_skill_user_domain"),
        )
        op.create_index("ix_site_skills_user_id", "site_skills", ["user_id"])


def downgrade() -> None:
    insp = sa.inspect(op.get_bind())
    tables = set(insp.get_table_names())
    for t in ("site_skills", "site_credentials"):
        if t in tables:
            op.drop_table(t)
    if "application_run" in tables:
        have = {c["name"] for c in insp.get_columns("application_run")}
        if "ix_application_run_agent_token_hash" in {i["name"] for i in insp.get_indexes("application_run")}:
            op.drop_index("ix_application_run_agent_token_hash", table_name="application_run")
        for name, _, _ in _RUN_COLUMNS:
            if name in have:
                op.drop_column("application_run", name)
