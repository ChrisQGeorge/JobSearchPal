"""Jev scoring-prompt settings API.

Exposes the five scoring dimensions' prompts (instructions + ordered
worst→best criteria) and their weights in the overall average, so the
user can tell Jev what to prioritize from Settings → Jev scoring. The
candidate profile/state block and the apply yes/no judgment are
deliberately not exposed. Overrides persist on the claude_config volume
(see app/skills/jev.py) and apply to the next score run — no restart.
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.user import User
from app.skills.jev import (
    MAX_CRITERIA,
    MAX_WEIGHT,
    MIN_CRITERIA,
    get_scoring_config,
    save_scoring_config,
)

router = APIRouter(prefix="/jev", tags=["jev"])


class DimensionOverrideIn(BaseModel):
    instructions: str = Field(min_length=1, max_length=2000)
    criteria: list[str] = Field(
        min_length=MIN_CRITERIA, max_length=MAX_CRITERIA
    )


class ApplyQuestionIn(BaseModel):
    """The "worth applying" yes/no question behind GO / MAYBE / NO-GO."""

    instructions: str = Field(min_length=1, max_length=4000)
    criteria_true: str = Field(min_length=1, max_length=1000)
    criteria_false: str = Field(min_length=1, max_length=1000)
    go_threshold: float = Field(ge=0, le=1)
    nogo_threshold: float = Field(ge=0, le=1)


class JevSettingsIn(BaseModel):
    """Full replacement write: a dimension missing from `overrides` (or
    mapped to null) resets to its default prompt; a weight missing from
    `weights` resets to 1.0. `apply` omitted keeps the saved apply
    question; send the defaults to reset it."""

    overrides: dict[str, Optional[DimensionOverrideIn]] = {}
    weights: dict[str, float] = {}
    apply: Optional[ApplyQuestionIn] = None
    # Email-triage yes/no questions {intent: text}; omitted keeps saved.
    email_questions: Optional[dict[str, str]] = None
    # Minimum subscore per dimension (0 = off); omitted keeps saved.
    floors: Optional[dict[str, int]] = None
    # Hard-blocker settings (see app/skills/jev_blockers.clean_config);
    # omitted keeps saved.
    blockers: Optional[dict] = None


async def reverdict_all(db: AsyncSession, user: User) -> dict:
    """Re-apply the current verdict settings to every Jev-scored job from
    its stored answers — no Jev calls. Returns counts."""
    from sqlalchemy import select

    from app.api.v1.jobs import apply_jev_verdict
    from app.models.jobs import TrackedJob
    from app.models.preferences import JobCriterion

    crit = {
        cid: cat
        for cid, cat in (
            await db.execute(
                select(JobCriterion.id, JobCriterion.category).where(
                    JobCriterion.user_id == user.id, JobCriterion.deleted_at.is_(None),
                    JobCriterion.tier == "unacceptable",
                )
            )
        ).all()
    }
    jobs = (
        await db.execute(
            select(TrackedJob).where(
                TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None),
                TrackedJob.jd_analysis["engine"].as_string() == "jev",
            )
        )
    ).scalars().all()
    changed = moved = 0
    for job in jobs:
        before = (job.jd_analysis or {}).get("recommendation")
        if apply_jev_verdict(job, crit):
            moved += 1
        if (job.jd_analysis or {}).get("recommendation") != before:
            changed += 1
    await db.commit()
    return {"jobs": len(jobs), "changed": changed, "moved_not_interested": moved}


async def _decorate(cfg: dict, db: AsyncSession, user: User) -> dict:
    from app.api.v1.jobs import unacceptable_industries

    cfg["limits"] = {
        "min_criteria": MIN_CRITERIA,
        "max_criteria": MAX_CRITERIA,
        "max_weight": MAX_WEIGHT,
    }
    # What Jev's apply question is told to treat as a hard blocker
    # (managed on Settings → Criteria List, category "Industry").
    cfg["unacceptable_industries"] = await unacceptable_industries(db, user.id)
    # Everything the hard-blocker panel shows: the preference value behind
    # each blocker (None = not set, so it can't fire) and every
    # unacceptable criterion with its current hard/soft state.
    from sqlalchemy import select

    from app.models.preferences import JobCriterion, JobPreferences, WorkAuthorization
    from app.skills.jev_blockers import blocker_values, clean_config, criterion_hard

    prefs = (await db.execute(select(JobPreferences).where(
        JobPreferences.user_id == user.id, JobPreferences.deleted_at.is_(None)))).scalars().first()
    wa = (await db.execute(select(WorkAuthorization).where(
        WorkAuthorization.user_id == user.id, WorkAuthorization.deleted_at.is_(None)))).scalars().first()
    crits = (await db.execute(select(JobCriterion).where(
        JobCriterion.user_id == user.id, JobCriterion.deleted_at.is_(None),
        JobCriterion.tier == "unacceptable").order_by(JobCriterion.category, JobCriterion.value))).scalars().all()
    bcfg = clean_config(cfg["blockers"])
    cfg["blockers"]["values"] = blocker_values(prefs, wa)
    cfg["blockers"]["dealbreaker_lines"] = [
        l.strip(" -*\t") for l in ((prefs.dealbreakers_notes or "") if prefs else "").splitlines() if l.strip(" -*\t")
    ]
    cfg["blockers"]["criteria"] = [
        {"id": c.id, "category": c.category, "value": c.value, "notes": c.notes,
         "hard": criterion_hard(bcfg, c.id, c.category)}
        for c in crits
    ]
    from app.skills.jev import email_questions_view

    cfg["email_questions"] = email_questions_view()
    return cfg


@router.get("/scoring-settings")
async def get_settings(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    return await _decorate(get_scoring_config(), db, user)


@router.put("/scoring-settings")
async def put_settings(
    payload: JevSettingsIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    if payload.apply is not None and payload.apply.nogo_threshold >= payload.apply.go_threshold:
        raise HTTPException(
            status_code=422,
            detail="The NO-GO threshold must be below the GO threshold.",
        )
    overrides = {
        k: (v.model_dump() if v is not None else None)
        for k, v in payload.overrides.items()
    }
    cfg = save_scoring_config(
        overrides,
        payload.weights,
        payload.apply.model_dump() if payload.apply is not None else None,
        payload.floors,
        payload.blockers,
    )
    if payload.email_questions is not None:
        from app.skills.jev import save_email_questions

        save_email_questions(payload.email_questions)
    out = await _decorate(cfg, db, user)
    out["reverdict"] = await reverdict_all(db, user)
    return out
