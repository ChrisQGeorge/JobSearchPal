"""Workflow API — the end-to-end pipeline settings, live counts per step,
run-now / preview, and the question auditor. See app/skills/workflow.py."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.skills import workflow as wf

router = APIRouter(prefix="/workflow", tags=["workflow"])


async def _counts(db: AsyncSession, user: User) -> dict[str, Any]:
    """What's waiting at each step right now."""
    from app.api.v1.sources import LeadFilterIn, _lead_where
    from app.models.autoapply import ApplyRun
    from app.models.jobs import JobFetchQueue, TrackedJob
    from app.models.sources import JobLead, JobSource

    cfg = wf.get_config(user)
    p = cfg["promote"]
    f = LeadFilterIn(state="new", use_filters=p["use_filters"], dedupe=p["dedupe"], hide_applied=p["applied_before"] != "add")
    leads = (await db.execute(select(func.count()).select_from(JobLead).where(*_lead_where(user.id, f)))).scalar_one()
    src_rows = (await db.execute(select(JobSource.enabled).where(JobSource.user_id == user.id))).scalars().all()
    by_status = dict((await db.execute(
        select(TrackedJob.status, func.count()).where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None))
        .group_by(TrackedJob.status)
    )).all())
    unscored = (await db.execute(
        select(func.count()).select_from(JobFetchQueue).where(
            JobFetchQueue.user_id == user.id, JobFetchQueue.kind.in_(("fetch", "score")),
            JobFetchQueue.state.in_(("queued", "running")),
        )
    )).scalar_one()
    runs = dict((await db.execute(
        select(ApplyRun.state, func.count()).where(ApplyRun.user_id == user.id,
                                                   ApplyRun.state.in_(("queued", "running", "awaiting_user")))
        .group_by(ApplyRun.state)
    )).all())
    parked = (await db.execute(
        select(func.count()).select_from(TrackedJob).where(
            TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None), TrackedJob.status == "awaiting_human",
            TrackedJob.awaiting_human_reason.like("Auto-apply run #%"),
            or_(TrackedJob.awaiting_human_resolution.is_(None), TrackedJob.awaiting_human_resolution == ""),
        )
    )).scalar_one()
    return {
        "sources": {"total": len(src_rows), "enabled": sum(1 for e in src_rows if e)},
        "leads_ready": int(leads),
        "scoring": int(unscored),
        "to_review": int(by_status.get("to_review", 0)),
        "interested": int(by_status.get("interested", 0)),
        "apply_queue": int(runs.get("queued", 0)),
        "applying": int(runs.get("running", 0)) + int(runs.get("awaiting_user", 0)),
        "awaiting_human": int(parked),
    }


async def _view(db: AsyncSession, user: User) -> dict:
    out = {
        "config": wf.get_config(user),
        "state": wf.get_state(user),
        "condition_types": wf.CONDITION_TYPES,
        "running": user.id in wf.RUNNING,
        "counts": await _counts(db, user),
    }
    await db.commit()
    return out


@router.get("")
async def get_workflow(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    return await _view(db, user)


@router.put("")
async def put_workflow(payload: dict, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    u = await db.get(User, user.id)
    cfg = wf.save_config(u, payload.get("config", payload))
    await db.commit()
    wf.set_enabled(u.id, cfg["enabled"])
    if cfg["enabled"]:
        wf.kick(u.id)  # catch up on everything waiting under the new settings
    return await _view(db, u)


class RunIn(BaseModel):
    steps: Optional[list[str]] = None  # None = the whole cycle (enabled steps)
    dry_run: bool = False


@router.post("/run")
async def run_now(payload: RunIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    """Run the cycle (or chosen steps) now. dry_run = preview what would
    happen without changing anything."""
    steps = [s for s in (payload.steps or []) if s in wf.STEPS] or None
    if user.id in wf.RUNNING:
        raise HTTPException(status_code=409, detail="The workflow is already running — try again in a moment.")
    await db.commit()  # hold no connection while the steps run
    wf.RUNNING.add(user.id)
    try:
        return await wf.run_cycle(user.id, "preview" if payload.dry_run else "manual", steps, payload.dry_run)
    finally:
        wf.RUNNING.discard(user.id)


@router.post("/audit")
async def audit_now(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    """Audit every parked auto-apply question not audited yet, now."""
    await db.commit()
    done = await wf.audit_pending(user.id, limit=10)
    return {"audited": done}
