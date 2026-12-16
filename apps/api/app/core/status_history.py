"""Records every tracked-job status change in job_status_changes.

One session hook catches every path that changes a status through the ORM
(the job editor, bulk changes and their undo, auto-archive, auto-apply,
email automation, the Sol outbox, imports), so the history can't drift
from what actually happened.

Who made the change: set `job._status_source = "<source>"` before the
flush (default "app"). Sources: user, auto_archive, auto_apply, email,
sol, import, undo.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import event, insert, inspect as sa_inspect
from sqlalchemy.orm import Session

log = logging.getLogger(__name__)

_PENDING_KEY = "_jsp_status_changes"


@event.listens_for(Session, "before_flush")
def _collect(session: Session, _ctx, _instances) -> None:
    """Note the transitions now (attribute history is still intact); the
    rows are written after the flush, once new jobs have their ids."""
    from app.models.jobs import TrackedJob

    try:
        pending = session.info.setdefault(_PENDING_KEY, [])
        for obj in list(session.new) + list(session.dirty):
            if not isinstance(obj, TrackedJob):
                continue
            hist = sa_inspect(obj).attrs.status.history
            if obj in session.new:
                # A new job: its first status (a column default is only
                # known after the flush — resolved in _write).
                old, new = None, (hist.added[0] if hist.added else None)
            else:
                if not hist.added:
                    continue
                new = hist.added[0]
                old = hist.deleted[0] if hist.deleted else None
                if old is None or old == new or new is None:
                    continue
            pending.append((obj, old, new, getattr(obj, "_status_source", None) or "app"))
    except Exception:  # noqa: BLE001 — history must never block a job update
        log.exception("status history: collecting changes failed (update continues)")


@event.listens_for(Session, "after_flush")
def _write(session: Session, _ctx) -> None:
    pending = session.info.pop(_PENDING_KEY, None)
    if not pending:
        return
    from app.models.jobs import JobStatusChange

    now = datetime.now(timezone.utc)
    rows = [
        {
            "tracked_job_id": obj.id,
            "user_id": obj.user_id,
            "from_status": old,
            "to_status": new or obj.status,
            "changed_at": now,
            "source": str(source)[:32],
            "undone": False,
        }
        for obj, old, new, source in pending
        if obj.id is not None and (new or obj.status)
    ]
    if not rows:
        return
    try:
        # Core insert on the flush's own connection: same transaction, no
        # re-entrant flush.
        session.connection().execute(insert(JobStatusChange.__table__), rows)
    except Exception:  # noqa: BLE001
        log.exception("status history: writing %d change(s) failed (update continues)", len(rows))


@event.listens_for(Session, "after_rollback")
def _clear(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)
