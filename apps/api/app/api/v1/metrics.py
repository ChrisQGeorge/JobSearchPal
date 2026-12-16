"""MetricSnapshot materialization + job-strategy-advisor."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.deps import get_current_user
from app.models.jobs import InterviewRound, TrackedJob
from app.models.operational import MetricSnapshot
from app.models.user import User
from app.skills.prompt_registry import render_prompt

log = logging.getLogger(__name__)
router = APIRouter(prefix="/metrics", tags=["metrics"])


POST_APPLY = {"responded", "screening", "interviewing", "assessment", "offer", "won"}


class SnapshotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    metric_key: str
    period: str
    period_start: Optional[date]
    period_end: Optional[date]
    value: Optional[dict]
    computed_at: datetime
    created_at: datetime


async def _compute_snapshot(db: AsyncSession, user_id: int) -> dict[str, Any]:
    today = date.today()
    week_ago = today - timedelta(days=7)
    thirty_ago = today - timedelta(days=30)

    # Do the counting in MySQL, not in Python. Previously we pulled every
    # job's (status, date_applied, updated_at) back and looped — at a few
    # thousand jobs that's thousands of rows over the wire just to produce
    # ~12 numbers. Conditional aggregates push the whole rollup into the
    # engine; only the scalar result row comes back. (This is what a SQL
    # view would buy us too — a view is just this query saved server-side.
    # It wouldn't *cache* anything; MetricSnapshot is our cache layer.)
    applied = TrackedJob.date_applied.isnot(None)
    responded = and_(applied, TrackedJob.status.in_(POST_APPLY))
    ttr = func.datediff(TrackedJob.updated_at, TrackedJob.date_applied)
    agg = (
        await db.execute(
            select(
                func.count().label("total_jobs"),
                func.coalesce(func.sum(case((applied, 1), else_=0)), 0).label(
                    "applied_count"
                ),
                func.coalesce(func.sum(case((responded, 1), else_=0)), 0).label(
                    "responded_count"
                ),
                func.coalesce(
                    func.sum(
                        case((TrackedJob.status.in_(("offer", "won")), 1), else_=0)
                    ),
                    0,
                ).label("offers_count"),
                func.coalesce(
                    func.sum(case((TrackedJob.status == "won", 1), else_=0)), 0
                ).label("wins_count"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(applied, TrackedJob.date_applied >= week_ago), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("applied_this_week"),
                func.coalesce(
                    func.sum(
                        case(
                            (and_(applied, TrackedJob.date_applied >= thirty_ago), 1),
                            else_=0,
                        )
                    ),
                    0,
                ).label("applied_30d"),
                func.avg(
                    case(
                        (
                            and_(
                                responded,
                                TrackedJob.updated_at.isnot(None),
                                ttr >= 0,
                            ),
                            ttr,
                        ),
                        else_=None,
                    )
                ).label("avg_ttr"),
            ).where(
                TrackedJob.user_id == user_id,
                TrackedJob.deleted_at.is_(None),
            )
        )
    ).one()

    # Per-status breakdown: one GROUP BY, a row per distinct status.
    status_counts = {
        s: c
        for s, c in (
            await db.execute(
                select(TrackedJob.status, func.count())
                .where(
                    TrackedJob.user_id == user_id,
                    TrackedJob.deleted_at.is_(None),
                )
                .group_by(TrackedJob.status)
            )
        ).all()
    }

    # Interview rounds: same conditional-aggregate treatment.
    round_agg = (
        await db.execute(
            select(
                func.count().label("rounds_total"),
                func.coalesce(
                    func.sum(case((InterviewRound.outcome == "passed", 1), else_=0)),
                    0,
                ).label("rounds_passed"),
                func.coalesce(
                    func.sum(case((InterviewRound.outcome == "failed", 1), else_=0)),
                    0,
                ).label("rounds_failed"),
            )
            .select_from(InterviewRound)
            .join(TrackedJob, TrackedJob.id == InterviewRound.tracked_job_id)
            .where(
                TrackedJob.user_id == user_id,
                InterviewRound.deleted_at.is_(None),
            )
        )
    ).one()

    applied_count = int(agg.applied_count)
    responded_count = int(agg.responded_count)
    rounds_passed = int(round_agg.rounds_passed)
    rounds_failed = int(round_agg.rounds_failed)

    return {
        "total_jobs": int(agg.total_jobs),
        "status_counts": status_counts,
        "applied_count": applied_count,
        "responded_count": responded_count,
        "response_rate": round(responded_count / applied_count * 100, 1)
        if applied_count
        else None,
        "offers_count": int(agg.offers_count),
        "wins_count": int(agg.wins_count),
        "applied_this_week": int(agg.applied_this_week),
        "applied_last_30_days": int(agg.applied_30d),
        "avg_days_to_response": round(float(agg.avg_ttr), 1)
        if agg.avg_ttr is not None
        else None,
        "rounds_total": int(round_agg.rounds_total),
        "rounds_passed": rounds_passed,
        "rounds_failed": rounds_failed,
        "round_pass_rate": round(rounds_passed / (rounds_passed + rounds_failed) * 100, 1)
        if (rounds_passed + rounds_failed)
        else None,
    }


@router.post("/snapshot", response_model=SnapshotOut)
async def create_snapshot(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> MetricSnapshot:
    value = await _compute_snapshot(db, user.id)
    snap = MetricSnapshot(
        user_id=user.id,
        metric_key="pipeline_summary",
        period="ad_hoc",
        period_start=None,
        period_end=date.today(),
        value=value,
        computed_at=datetime.now(tz=timezone.utc),
    )
    db.add(snap)
    await db.commit()
    await db.refresh(snap)
    return snap


class FunnelStageOut(BaseModel):
    stage: str
    count: int
    rate_from_applied: Optional[float] = None  # % of `applied` that reached this stage


class FunnelBySourceRowOut(BaseModel):
    source: str  # source_platform name, or "(unknown)" for null
    total: int
    stages: list[FunnelStageOut]


# Per-source funnel stages, from the job status history: a job counts for
# every stage it ever reached (an application later lost still counts as
# applied / interviewed).
_FUNNEL_STAGES: list[tuple[str, set[str]]] = [
    ("applied", {"applied", "responded", "screening", "interviewing", "assessment", "offer", "won"}),
    ("responded", {"responded", "screening", "interviewing", "assessment", "offer", "won"}),
    ("interviewing", {"interviewing", "offer", "won"}),
    ("offer", {"offer", "won"}),
    ("won", {"won"}),
]


async def _load_pipeline_rows(db: AsyncSession, user_id: int, with_source: bool = False):
    """(jobs, history) for the user's live jobs. jobs: (id, status,
    date_applied[, source_platform]); history: (job_id, to_status,
    changed_at, source), undone rows excluded."""
    from app.models.jobs import JobStatusChange

    cols = [TrackedJob.id, TrackedJob.status, TrackedJob.date_applied]
    if with_source:
        cols.append(TrackedJob.source_platform)
    jobs = (
        await db.execute(
            select(*cols).where(TrackedJob.user_id == user_id, TrackedJob.deleted_at.is_(None))
        )
    ).all()
    history = (
        await db.execute(
            select(JobStatusChange.tracked_job_id, JobStatusChange.to_status,
                   JobStatusChange.changed_at, JobStatusChange.source)
            .join(TrackedJob, TrackedJob.id == JobStatusChange.tracked_job_id)
            .where(JobStatusChange.user_id == user_id, JobStatusChange.undone.is_(False),
                   TrackedJob.deleted_at.is_(None))
        )
    ).all()
    return jobs, history


@router.get("/funnel-by-source", response_model=list[FunnelBySourceRowOut])
async def funnel_by_source(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[FunnelBySourceRowOut]:
    """Application-to-response funnel grouped by source_platform — "where
    am I getting traction?". Rows sorted by tracked jobs, descending."""
    from app.skills.pipeline_stats import reached_sets

    jobs, history = await _load_pipeline_rows(db, user.id, with_source=True)
    reached = reached_sets([(j[0], j[1], j[2]) for j in jobs], history)
    by_source: dict[str, list[set[str]]] = {}
    for jid, _status, _applied, platform in jobs:
        key = (platform or "").strip() or "(unknown)"
        by_source.setdefault(key, []).append(reached.get(jid, set()))

    out: list[FunnelBySourceRowOut] = []
    for source, sets in by_source.items():
        applied_count = sum(1 for r in sets if r & _FUNNEL_STAGES[0][1])
        stages = []
        for stage, accepted in _FUNNEL_STAGES:
            n = sum(1 for r in sets if r & accepted)
            stages.append(FunnelStageOut(
                stage=stage, count=n,
                rate_from_applied=round(100 * n / applied_count, 1) if applied_count else None,
            ))
        out.append(FunnelBySourceRowOut(source=source, total=len(sets), stages=stages))
    out.sort(key=lambda r: -r.total)
    return out


@router.get("/pipeline-history")
async def pipeline_history(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Lifetime pipeline stats: every stage each job ever reached, what
    became of the applications, where losses happened, what closed jobs
    without an application (and whether that was automatic), timings and
    weekly application volume. See app/skills/pipeline_stats.py."""
    from app.models.autoapply import ApplyRun
    from app.skills.pipeline_stats import compute

    jobs, history = await _load_pipeline_rows(db, user.id)
    runs = {
        state: int(n)
        for state, n in (
            await db.execute(
                select(ApplyRun.state, func.count()).where(ApplyRun.user_id == user.id).group_by(ApplyRun.state)
            )
        ).all()
    }
    rounds = (
        await db.execute(
            select(func.count(InterviewRound.id))
            .join(TrackedJob, TrackedJob.id == InterviewRound.tracked_job_id)
            .where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None),
                   InterviewRound.deleted_at.is_(None))
        )
    ).scalar_one()
    out = compute(jobs, history, runs)
    out["interview_rounds"] = int(rounds or 0)
    return out


@router.get("/pipeline-flow")
async def pipeline_flow(
    days: Optional[int] = None,
    source: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Sankey data: every job's path through the pipeline over its whole
    status history (reconstructed rows included), grouped by identical
    (entry, path, outcome). Filters: jobs added in the last `days` days,
    and one source platform ("(unknown)" for none)."""
    from app.models.jobs import JobStatusChange
    from app.skills.pipeline_stats import flow

    where = [TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None)]
    if days and days > 0:
        where.append(TrackedJob.created_at >= datetime.now(timezone.utc) - timedelta(days=days))
    platform = func.coalesce(func.nullif(func.trim(TrackedJob.source_platform), ""), "(unknown)")
    # Source options are counted before the source filter so the menu
    # doesn't shrink to the one you picked.
    sources = [
        {"source": src, "count": int(n)}
        for src, n in (
            await db.execute(select(platform, func.count()).where(*where).group_by(platform)
                             .order_by(func.count().desc()))
        ).all()
    ]
    if source:
        where.append(platform == source)
    jobs = (await db.execute(select(TrackedJob.id, TrackedJob.status, TrackedJob.date_applied).where(*where))).all()
    ids = select(TrackedJob.id).where(*where)
    history = (
        await db.execute(
            select(JobStatusChange.tracked_job_id, JobStatusChange.to_status,
                   JobStatusChange.changed_at, JobStatusChange.source)
            .where(JobStatusChange.user_id == user.id, JobStatusChange.undone.is_(False),
                   JobStatusChange.tracked_job_id.in_(ids))
        )
    ).all()
    return {"total": len(jobs), "groups": flow(jobs, history), "sources": sources}


@router.get("/snapshots", response_model=list[SnapshotOut])
async def list_snapshots(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[MetricSnapshot]:
    stmt = (
        select(MetricSnapshot)
        .where(MetricSnapshot.user_id == user.id)
        .order_by(MetricSnapshot.computed_at.desc())
        .limit(50)
    )
    return list((await db.execute(stmt)).scalars().all())


# ---------- job-strategy-advisor -------------------------------------------


_STRATEGY_PROMPT = """You're advising a job-seeker on pipeline strategy.

Recent pipeline snapshot:
{snapshot}

Historical snapshots (if any) — look for trends:
{history}

Top unresolved tracked jobs (those not in won/lost/withdrawn/ghosted/archived):
{hot_jobs}

Return ONE JSON object, no prose, no markdown fences:

{{
  "headline": string,             // one-sentence read of where they stand
  "working_well": string[],       // 2-4 bullets on what the data says is working
  "struggling": string[],         // 2-4 bullets on what's weak or stalling
  "next_actions": string[],       // 3-6 concrete, specific next actions
  "risks": string[],              // 1-3 watch-outs (burnout pace, pipeline gaps, etc.)
  "warning": string | null
}}
"""


class StrategyOut(BaseModel):
    headline: str
    working_well: list[str] = []
    struggling: list[str] = []
    next_actions: list[str] = []
    risks: list[str] = []
    warning: Optional[str] = None


def _extract_json(text: str) -> Optional[dict]:
    """Re-export the canonical robust extractor — same one the JD
    analyzer uses. Repairs `\\'` and smart quotes, walks every `{`
    position with raw_decode, dict-only return type."""
    from app.api.v1.jobs import _extract_json_object
    return _extract_json_object(text)


async def build_strategy_prompt(db: AsyncSession, user_id: int) -> str:
    """Assemble the strategy-advisor prompt: fresh snapshot + snapshot
    history + hot jobs, all inlined (no tools needed at run time).
    Shared by the queue worker's `strategy` handler."""
    # Fresh snapshot for the live view.
    current = await _compute_snapshot(db, user_id)

    # Previous snapshots for trend-spotting. Filter to pipeline_summary —
    # the table also stores strategy_briefing RESULTS now, which must not
    # feed back into the prompt as "history".
    past = list(
        (
            await db.execute(
                select(MetricSnapshot)
                .where(
                    MetricSnapshot.user_id == user_id,
                    MetricSnapshot.metric_key == "pipeline_summary",
                )
                .order_by(MetricSnapshot.computed_at.desc())
                .limit(5)
            )
        ).scalars().all()
    )
    history = [
        {
            "computed_at": s.computed_at.isoformat(),
            "value": s.value,
        }
        for s in past
    ]

    hot_jobs = list(
        (
            await db.execute(
                select(TrackedJob)
                .where(
                    TrackedJob.user_id == user_id,
                    TrackedJob.deleted_at.is_(None),
                    TrackedJob.status.in_(
                        [
                            "watching",
                            "interested",
                            "applied",
                            "responded",
                            "screening",
                            "interviewing",
                            "assessment",
                            "offer",
                        ]
                    ),
                )
                .order_by(TrackedJob.updated_at.desc())
                .limit(15)
            )
        ).scalars().all()
    )
    hot = [
        {
            "id": j.id,
            "title": j.title,
            "status": j.status,
            "date_applied": j.date_applied.isoformat() if j.date_applied else None,
            "priority": j.priority,
            "fit_score": (j.fit_summary or {}).get("score")
            if isinstance(j.fit_summary, dict)
            else None,
        }
        for j in hot_jobs
    ]

    return render_prompt("strategy", dict(
        snapshot=json.dumps(current, indent=2),
        history=json.dumps(history, indent=2) if history else "(no history yet)",
        hot_jobs=json.dumps(hot, indent=2) if hot else "(no active jobs)",
    )).text


def parse_strategy_output(final_text: str) -> dict:
    """Extract + normalize the advisor's JSON into a StrategyOut-shaped
    dict. Raises ValueError with a raw-output snippet on garbage so the
    queue worker can decide between rate-limit parking and a permanent
    failure. Shared by the worker's `strategy` handler."""
    data = _extract_json(final_text)
    if not isinstance(data, dict):
        snippet = (final_text or "").strip()
        if len(snippet) > 600:
            snippet = snippet[:300] + " […] " + snippet[-300:]
        raise ValueError(
            "Strategy skill returned no parseable JSON object. "
            f"Raw output (truncated): {snippet!r}"
        )

    # Defensive coercion: the model sometimes returns strings where lists
    # are expected, or vice versa. Normalize to the schema or skip.
    def _as_str_list(v: Any) -> list[str]:
        if isinstance(v, list):
            return [str(x) for x in v if x is not None]
        if isinstance(v, str) and v.strip():
            return [v.strip()]
        return []

    headline = str(data.get("headline") or "").strip()
    if not headline:
        raise ValueError("Strategy skill returned a JSON object with no headline.")
    return StrategyOut(
        headline=headline,
        working_well=_as_str_list(data.get("working_well"))[:6],
        struggling=_as_str_list(data.get("struggling"))[:6],
        next_actions=_as_str_list(data.get("next_actions"))[:8],
        risks=_as_str_list(data.get("risks"))[:4],
        warning=(str(data["warning"]) if data.get("warning") else None),
    ).model_dump()


@router.post("/strategy")
async def job_strategy(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Queue a strategy-briefing run. The advisor takes 30-120s of model
    time — previously this endpoint ran it in the foreground and the
    Next.js proxy would time the request out into a bodyless 500 (the
    same failure that moved tailoring to the queue). The worker stores
    the finished briefing as a `strategy_briefing` MetricSnapshot;
    fetch it via GET /metrics/strategy/latest."""
    from app.models.jobs import JobFetchQueue

    task = JobFetchQueue(
        user_id=user.id,
        kind="strategy",
        label="Strategy briefing",
        url="",
        payload={},
        state="queued",
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return {"queued": True, "queue_id": task.id}


@router.get("/strategy/latest")
async def latest_strategy(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Newest stored strategy briefing (or nulls when none exists yet).
    The dashboard shows this on load and polls it after queueing a run."""
    snap = (
        await db.execute(
            select(MetricSnapshot)
            .where(
                MetricSnapshot.user_id == user.id,
                MetricSnapshot.metric_key == "strategy_briefing",
            )
            .order_by(MetricSnapshot.computed_at.desc())
            .limit(1)
        )
    ).scalars().first()
    if snap is None or not isinstance(snap.value, dict):
        return {"computed_at": None, "result": None}
    return {"computed_at": snap.computed_at.isoformat(), "result": snap.value}
