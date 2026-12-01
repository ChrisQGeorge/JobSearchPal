"""Auto-apply: an LLM agent applying to a tracked job in a real, visible
Chrome (logic: app/skills/autoapply.py; API: app/api/v1/autoapply.py).

`application_run` / `application_run_step` / `question_answer` were created
by migration 0023 for an earlier (never wired-up) attempt; 0038 adds the
columns this implementation needs plus site credentials and site skills."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, IdMixin


class ApplyRun(Base, IdMixin):
    """One attempt by the agent to apply to one job.

    state: queued → running ⇄ awaiting_user → submitted | failed | cancelled
    """

    __tablename__ = "application_run"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tracked_job_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("tracked_jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tier: Mapped[str] = mapped_column(String(16), nullable=False, default="agent")
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued", index=True)
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    cost_usd: Mapped[Optional[float]] = mapped_column(Numeric(10, 4), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # A question the agent is waiting on (state=awaiting_user) and its answer.
    pending_question: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pending_question_hash: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    user_answer: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # 0038 additions.
    apply_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    instructions: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    auto_submit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    model: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    agent_token_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    result: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class ApplyRunStep(Base, IdMixin):
    """What the agent did, in order: tool calls, notes, questions, answers."""

    __tablename__ = "application_run_step"

    run_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("application_run.id", ondelete="CASCADE"), nullable=False, index=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # tool | note | ask_user | answer | progress | error | finish
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    payload: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    screenshot_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)


class QuestionAnswer(Base, IdMixin):
    """Reusable answers to application questions ("Are you willing to
    relocate?"), keyed by a hash of the normalized question text."""

    __tablename__ = "question_answer"
    __table_args__ = (UniqueConstraint("user_id", "question_hash", name="uq_question_answer_user_hash"),)

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_hash: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    question_text: Mapped[str] = mapped_column(String(2000), nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False, default="manual")
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class SiteCredential(Base, IdMixin):
    """A login the agent may use on one site. Password / TOTP seed are
    AES-GCM encrypted (app.core.security) and only ever leave the API as
    keystrokes typed by the browser's vault helper — never to the model."""

    __tablename__ = "site_credentials"

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Registrable domain the login belongs to, e.g. "linkedin.com",
    # "acme.wd5.myworkdayjobs.com" (exact tenant) or "myworkdayjobs.com".
    domain: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    encrypted_password: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    encrypted_totp: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    notes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    deleted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class SiteSkill(Base, IdMixin):
    """Learned know-how for navigating one site (login flow, where Apply
    is, form quirks). The agent reads it before acting on that site and
    rewrites it after each run; the user can edit it."""

    __tablename__ = "site_skills"
    __table_args__ = (UniqueConstraint("user_id", "domain", name="uq_site_skill_user_domain"),)

    user_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    content_md: Mapped[str] = mapped_column(Text, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(16), nullable=False, default="agent")
    runs_used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
