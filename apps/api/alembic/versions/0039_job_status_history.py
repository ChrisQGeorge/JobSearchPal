"""Job status history (job_status_changes) + reconstruction of the past.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-16

From now on every status change is recorded as it happens
(app/core/status_history.py). The past is rebuilt from what the app
already kept:
  - the activity log: "Status changed: `a` → `b`", "Auto-archived from
    `a`", "Auto-closed as ghosted from `a`", "moved from `a` to `b`"
    (auto-apply / Sol), "Undid bulk status change", "Created with status
    `x`", "Imported from Excel with status `x`";
  - stage events logged without a status change (an interview scheduled,
    a rejection email, …);
  - interview rounds (→ interviewing), date_applied (→ applied);
  - the current status, when the log doesn't end there.
Reconstructed rows carry a `backfill…` source.

Idempotent: the table is created if missing; the backfill only runs while
the table is empty.
"""
from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0039"
down_revision: Union[str, None] = "0038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_S = r"`([a-z_]+)`"
_CHANGED = re.compile(rf"Status changed: {_S} → {_S}")
_ARCHIVED = re.compile(rf"Auto-archived from {_S}")
_GHOSTED = re.compile(rf"Auto-closed as ghosted from {_S}")
_MOVED = re.compile(rf"moved from {_S} to {_S}")
_UNDID = re.compile(rf"Undid bulk status change: {_S} → back to {_S}")
_CREATED = re.compile(rf"(?:Created|Imported from Excel) with status {_S}")

# Activity-log event types that show a stage was reached even when no
# status change was logged with them.
_EVENT_STAGE = {
    "applied": "applied",
    "responded": "responded",
    "phone_screen": "screening",
    "interview_scheduled": "interviewing",
    "interview_completed": "interviewing",
    "assessment_assigned": "assessment",
    "assessment_completed": "assessment",
    "offer_received": "offer",
    "offer_accepted": "won",
    "rejection": "lost",
    "withdrawal": "withdrawn",
}


def _aware(v) -> datetime | None:
    if v is None:
        return None
    if isinstance(v, str):
        v = datetime.fromisoformat(v.replace("Z", "+00:00"))
    if not isinstance(v, datetime):  # a date
        v = datetime.combine(v, time(12, 0))
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


def _parse(details: str, event_type: str):
    """[(from, to, source, undo_of)] found in one activity-log entry."""
    d = details or ""
    out = []
    m = _UNDID.search(d)
    if m:
        return [(m.group(1), m.group(2), "backfill_undo", m.group(1))]
    for m in _CHANGED.finditer(d):
        out.append((m.group(1), m.group(2), "backfill_user", None))
    m = _ARCHIVED.search(d)
    if m:
        out.append((m.group(1), "archived", "backfill_auto_archive", None))
    m = _GHOSTED.search(d)
    if m:
        out.append((m.group(1), "ghosted", "backfill_auto_archive", None))
    m = _MOVED.search(d)
    if m:
        src = (
            "backfill_sol" if d.startswith("Sol reported")
            else "backfill_auto_apply" if ("auto-apply" in d.lower())
            else "backfill"
        )
        out.append((m.group(1), m.group(2), src, None))
    m = _CREATED.search(d)
    if m and not out:
        out.append((None, m.group(1), "backfill_created", None))
    return out


def _create_table() -> None:
    op.create_table(
        "job_status_changes",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), primary_key=True, autoincrement=True),
        sa.Column("tracked_job_id", sa.BigInteger(),
                  sa.ForeignKey("tracked_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("from_status", sa.String(32), nullable=True),
        sa.Column("to_status", sa.String(32), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("source", sa.String(32), nullable=False, server_default="app"),
        sa.Column("undone", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index("ix_job_status_changes_tracked_job_id", "job_status_changes", ["tracked_job_id"])
    op.create_index("ix_job_status_changes_user_id", "job_status_changes", ["user_id"])
    op.create_index("ix_job_status_changes_user_status", "job_status_changes", ["user_id", "to_status"])


def backfill(bind) -> int:
    """Rebuild each job's stage history. Returns rows written."""
    jobs = bind.execute(sa.text(
        "SELECT id, user_id, status, created_at, updated_at, date_applied FROM tracked_jobs"
    )).all()
    if not jobs:
        return 0
    events: dict[int, list] = {}
    for r in bind.execute(sa.text(
        "SELECT tracked_job_id, event_type, event_date, details_md, id FROM application_events "
        "ORDER BY tracked_job_id, event_date, id"
    )):
        events.setdefault(r[0], []).append(r)
    rounds: dict[int, datetime] = {}
    for jid, at in bind.execute(sa.text(
        "SELECT tracked_job_id, MIN(COALESCE(scheduled_at, created_at)) FROM interview_rounds "
        "WHERE deleted_at IS NULL GROUP BY tracked_job_id"
    )):
        rounds[jid] = _aware(at)

    rows: list[dict] = []
    for jid, uid, status, created_at, updated_at, date_applied in jobs:
        created = _aware(created_at) or datetime.now(timezone.utc)
        hist: list[dict] = []

        def add(frm, to, at, src):
            hist.append({"tracked_job_id": jid, "user_id": uid, "from_status": frm, "to_status": to,
                         "changed_at": at or created, "source": src, "undone": False})

        for _jid, etype, edate, details, _eid in events.get(jid, []):
            at = _aware(edate)
            found = _parse(details, etype)
            for frm, to, src, undo_of in found:
                live_now = [h for h in hist if not h["undone"]]
                if frm and (not live_now or live_now[-1]["to_status"] != frm) and not undo_of:
                    # "from `x`" proves the job was at x before — the log
                    # just never said when it got there.
                    add(live_now[-1]["to_status"] if live_now else None, frm,
                        (at or created) - timedelta(seconds=1), "backfill_inferred")
                if undo_of:
                    for h in reversed(hist):
                        if h["to_status"] == undo_of and not h["undone"]:
                            h["undone"] = True
                            break
                add(frm, to, at, src)
            if not found and etype in _EVENT_STAGE:
                add(None, _EVENT_STAGE[etype], at, "backfill_event")

        reached = {h["to_status"] for h in hist if not h["undone"]}
        if jid in rounds and "interviewing" not in reached:
            add(None, "interviewing", rounds[jid], "backfill_round")
        if date_applied is not None and "applied" not in reached:
            add(None, "applied", _aware(date_applied), "backfill_date")
        hist.sort(key=lambda h: h["changed_at"])
        live = [h for h in hist if not h["undone"]]
        if not live or live[-1]["to_status"] != status:
            add(live[-1]["to_status"] if live else None, status, _aware(updated_at) or created, "backfill_current")
        rows.extend(hist)

    for i in range(0, len(rows), 1000):
        bind.execute(
            sa.text(
                "INSERT INTO job_status_changes "
                "(tracked_job_id, user_id, from_status, to_status, changed_at, source, undone) "
                "VALUES (:tracked_job_id, :user_id, :from_status, :to_status, :changed_at, :source, :undone)"
            ),
            rows[i:i + 1000],
        )
    return len(rows)


def upgrade() -> None:
    bind = op.get_bind()
    if "job_status_changes" not in set(sa.inspect(bind).get_table_names()):
        _create_table()
    if bind.execute(sa.text("SELECT COUNT(*) FROM job_status_changes")).scalar_one() == 0:
        backfill(bind)


def downgrade() -> None:
    op.drop_table("job_status_changes")
