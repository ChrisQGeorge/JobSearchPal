"""Job Tracker: tracked jobs, application events, interview rounds.

Status transitions are free-form (any → any) per SRS REQ-FUNC-JOBS-001 but
always emit an ApplicationEvent so the audit/history is preserved.
"""

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status as http_status,
)
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete as sa_delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer, load_only

log = logging.getLogger(__name__)

from app.core.database import get_db, long_running
from app.core.deps import get_current_user, get_current_user_streaming
from app.models.history import Skill
from app.models.jobs import (
    ApplicationEvent,
    InterviewArtifact,
    InterviewRound,
    JobFetchQueue,
    Organization,
    TrackedJob,
)
from app.models.user import User
from app.scoring import apply_fit_score_to_job, compute_fit_score
from app.skills.prompt_registry import render_prompt
from app.schemas.jobs import (
    ApplicationEventIn,
    ApplicationEventOut,
    ARTIFACT_KINDS,
    FetchFromUrlIn,
    FetchedJobInfo,
    InterviewArtifactIn,
    InterviewArtifactOut,
    InterviewRoundIn,
    InterviewRoundOut,
    JOB_STATUSES,
    JobFetchQueueIn,
    JobFetchQueueOut,
    PRIORITIES,
    REMOTE_POLICIES,
    TrackedJobIn,
    TrackedJobOut,
    TrackedJobSummary,
    TrackedJobUpdate,
)
from app.skills.runner import ClaudeCodeError, run_claude_prompt

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _validate_status(v: Optional[str]) -> Optional[str]:
    if v is None:
        return v
    if v not in JOB_STATUSES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown status '{v}'. Allowed: {sorted(JOB_STATUSES)}",
        )
    return v


def _validate_simple(v: Optional[str], allowed: set[str], label: str) -> Optional[str]:
    if v is None or v == "":
        return None
    if v not in allowed:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown {label} '{v}'. Allowed: {sorted(allowed)}",
        )
    return v


async def _get_owned_job(
    db: AsyncSession, job_id: int, user_id: int
) -> TrackedJob:
    stmt = select(TrackedJob).where(
        TrackedJob.id == job_id,
        TrackedJob.user_id == user_id,
        TrackedJob.deleted_at.is_(None),
    )
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


def _is_deadlock(exc: Exception) -> bool:
    """True for MySQL deadlock (1213) / lock-wait-timeout (1205). Both are
    transient by nature — MySQL rolls the loser back and the retry usually
    wins. Triggered here when rapid review-flow PUTs + the parallel queue
    worker contend on the same tracked_jobs rows."""
    from sqlalchemy.exc import OperationalError

    if not isinstance(exc, OperationalError):
        return False
    orig = getattr(exc, "orig", None)
    args = getattr(orig, "args", None) if orig is not None else None
    code = args[0] if args else None
    return code in (1213, 1205)


def _normalize_source_url(url: str | None) -> str | None:
    """Cheap canonicalization for dedup matching. Trims whitespace and
    a single trailing slash; lower-cases the host. Query string is left
    alone — `?ref=` etc. can change while still being the same listing,
    but the user said "different URL → different job", so we don't
    strip query params here. Returns None for empty input."""
    if url is None:
        return None
    u = url.strip()
    if not u:
        return None
    # Lowercase scheme + host only; preserve case for the path which
    # some sites actually treat as case-sensitive.
    try:
        from urllib.parse import urlsplit, urlunsplit

        parts = urlsplit(u)
        netloc = parts.netloc.lower()
        scheme = parts.scheme.lower()
        path = parts.path.rstrip("/") if parts.path != "/" else parts.path
        u = urlunsplit((scheme, netloc, path, parts.query, parts.fragment))
    except Exception:
        # If urlsplit chokes on something weird, fall back to a literal
        # trim — don't let canonicalization block the import.
        u = u.rstrip("/")
    return u or None


def _url_match_candidates(url: str | None) -> list[str]:
    """Generate the handful of stored-URL forms that should count as the
    same listing as `url`: normalized, raw, ± trailing slash, http⇄https.

    Used to dedup with a bounded `WHERE source_url IN (...)` lookup
    instead of loading every job and normalizing in Python — the latter
    was O(all jobs) per import and got brutal past a few hundred rows.
    """
    norm = _normalize_source_url(url)
    if not norm:
        return []
    raw = (url or "").strip()
    cands: set[str] = {norm, raw}
    for base in (norm, raw.rstrip("/")):
        if not base:
            continue
        cands.add(base)
        cands.add(base + "/")
        if base.startswith("https://"):
            cands.add("http://" + base[len("https://"):])
            cands.add("http://" + base[len("https://"):] + "/")
        elif base.startswith("http://"):
            cands.add("https://" + base[len("http://"):])
            cands.add("https://" + base[len("http://"):] + "/")
    return [c for c in cands if c]


async def _find_existing_job_by_url(
    db: AsyncSession, user_id: int, url: str | None
) -> Optional[TrackedJob]:
    """Return the user's existing non-deleted TrackedJob with this
    `source_url`, or None.

    Matches a small candidate set of equivalent URL forms via an indexed
    `IN` query (see the (user_id, source_url) index). Trailing-slash and
    http/https variants collapse to the same row. Host-case-only
    differences (rare for job-board URLs) won't match — an acceptable
    trade since the product rule is "different URL = different job."
    """
    candidates = _url_match_candidates(url)
    if not candidates:
        return None
    return (
        await db.execute(
            select(TrackedJob)
            .where(
                TrackedJob.user_id == user_id,
                TrackedJob.deleted_at.is_(None),
                TrackedJob.source_url.in_(candidates),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def _org_names_for(
    db: AsyncSession, ids: set[int]
) -> dict[int, str]:
    if not ids:
        return {}
    rows = (
        await db.execute(
            select(Organization.id, Organization.name).where(
                Organization.id.in_(ids)
            )
        )
    ).all()
    return {row[0]: row[1] for row in rows}


# --- TrackedJob list / create / detail / update / delete --------------------

@router.get("/counts")
async def job_status_counts(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Return per-status job counts via a single GROUP BY. Cheap;
    the tracker page calls this on every filter change to refresh
    the pill labels without re-fetching the entire list."""
    rows = (
        await db.execute(
            select(TrackedJob.status, func.count(TrackedJob.id))
            .where(
                TrackedJob.user_id == user.id,
                TrackedJob.deleted_at.is_(None),
            )
            .group_by(TrackedJob.status)
        )
    ).all()
    counts: dict[str, int] = {s: int(n) for s, n in rows}
    return {"counts": counts, "total": sum(counts.values())}


# Submitted applications that are still open — "I have an active
# application there". Excludes pre-apply states and closed outcomes.
ACTIVE_APPLICATION_STATUSES = (
    "applied", "responded", "screening", "interviewing", "assessment", "offer",
)
_COMPANY_SUFFIXES = {
    "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation",
    "co", "company", "plc", "gmbh", "lp", "llp", "the",
}


def _company_key(name: Optional[str]) -> str:
    """Normalized company name: case/punctuation-insensitive, legal
    suffixes dropped ("Acme, Inc." == "acme")."""
    if not name:
        return ""
    words = re.sub(r"[^a-z0-9]+", " ", name.lower()).split()
    return " ".join(w for w in words if w not in _COMPANY_SUFFIXES)


def _json_num(v: object) -> Optional[float]:
    """A scalar pulled out of a JSON column in SQL: MySQL hands numbers
    back as text ("0.42"), SQLite as numbers; JSON null as "null"/None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v))
    except ValueError:
        return None


def _json_int(v: object) -> Optional[int]:
    n = _json_num(v)
    return int(n) if n is not None and n == int(n) else None


async def _compute_job_summaries(
    db: AsyncSession,
    user: User,
    status: Optional[str],
    q: Optional[str],
) -> list[TrackedJobSummary]:
    """Build the tracker list rows for one user.

    Extracted from the route handler so the new consolidated
    /tracker-view endpoint can reuse the exact same hydration logic
    inside a single session (jobs + counts + prefs in one round-trip)
    without us forking and drifting two implementations.
    """
    # Load ONLY the columns the summary row renders. `select(TrackedJob)`
    # pulls every column — including job_description (full JD Text, often
    # several KB each) plus notes / equity_notes / description and the
    # other unused Text/JSON blobs. At a few thousand jobs that's tens of
    # MB shipped just to draw a list. load_only keeps these as ORM objects
    # (so the JSON-reading logic below is unchanged) while deferring the
    # heavy columns we never touch here. required_skills IS listed (the
    # live skill-match fallback needs it); fit_summary / jd_analysis are
    # read as individual scalars in SQL, below.
    stmt = (
        select(TrackedJob)
        .options(
            load_only(
                TrackedJob.title,
                TrackedJob.status,
                TrackedJob.priority,
                TrackedJob.remote_policy,
                TrackedJob.location,
                TrackedJob.organization_id,
                TrackedJob.date_applied,
                TrackedJob.date_discovered,
                TrackedJob.updated_at,
                TrackedJob.salary_min,
                TrackedJob.salary_max,
                TrackedJob.salary_currency,
                TrackedJob.experience_level,
                TrackedJob.experience_years_min,
                TrackedJob.experience_years_max,
                TrackedJob.employment_type,
                TrackedJob.required_skills,
            )
        )
        .where(
            TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None)
        )
    )
    # fit_summary / jd_analysis are JSON blobs (the full Jev / LLM analysis,
    # KBs per job). The row only shows a handful of scalars from them, so
    # pull exactly those in SQL instead of shipping + parsing every blob.
    _fs, _jda = TrackedJob.fit_summary, TrackedJob.jd_analysis
    _dialect = db.get_bind().dialect.name
    _rf_len = (
        func.json_array_length(_jda, "$.red_flags")
        if _dialect == "sqlite"
        else func.json_length(_jda, "$.red_flags")
    )
    stmt = stmt.add_columns(
        _fs["score"].as_string().label("fs_score"),
        _fs["skill_match_total"].as_string().label("fs_smt"),
        _fs["skill_match_have"].as_string().label("fs_smh"),
        _fs["skill_match_pct"].as_string().label("fs_smp"),
        _jda["engine"].as_string().label("jda_engine"),
        _jda["recommendation"].as_string().label("jda_rec"),
        _jda["apply_probability"].as_string().label("jda_ap"),
        _jda["veto"].as_string().label("jda_veto"),
        _rf_len.label("jda_rf"),
    )
    if status:
        _validate_status(status)
        stmt = stmt.where(TrackedJob.status == status)
    if q:
        stmt = stmt.where(TrackedJob.title.ilike(f"%{q}%"))
    stmt = stmt.order_by(TrackedJob.updated_at.desc())
    rows = (await db.execute(stmt)).all()
    jobs = [r[0] for r in rows]
    extracted = {r[0].id: r for r in rows}

    # Hydrate organization names + industries and interview-round counts
    # in bulk. Industry rides along for the tracker's Industry column.
    org_ids = {j.organization_id for j in jobs if j.organization_id}
    org_meta: dict[int, tuple[str, Optional[str]]] = {}
    if org_ids:
        org_rows = (
            await db.execute(
                select(
                    Organization.id, Organization.name, Organization.industry
                ).where(Organization.id.in_(org_ids))
            )
        ).all()
        org_meta = {row[0]: (row[1], row[2]) for row in org_rows}

    def _norm(s: object) -> str:
        return re.sub(r"[^a-z0-9]+", " ", str(s).lower()).strip()

    # Skill-match heatmap is now denormalized onto fit_summary at score
    # time (see apply_fit_score_to_job). The tracker reads those stored
    # values directly. We only fall back to the live (memoized) compute
    # for jobs scored before that change — i.e. ones whose fit_summary
    # has no skill_match_total yet. The user's skill catalogue is loaded
    # lazily and only if at least one such legacy job exists, so a fully
    # migrated dataset does zero skill-match work + one fewer query.
    def _job_has_stored_skill_match(j: TrackedJob) -> bool:
        return _json_int(extracted[j.id].fs_smt) is not None

    needs_live_skill_match = any(
        not _job_has_stored_skill_match(j)
        and isinstance(j.required_skills, list)
        and j.required_skills
        for j in jobs
    )

    user_skill_terms: set[str] = set()
    if jobs and needs_live_skill_match:
        skill_rows = (
            await db.execute(
                select(Skill.name, Skill.aliases).where(
                    Skill.user_id == user.id, Skill.deleted_at.is_(None)
                )
            )
        ).all()
        for name, aliases in skill_rows:
            t = _norm(name)
            if t:
                user_skill_terms.add(t)
            if isinstance(aliases, list):
                for a in aliases:
                    ta = _norm(a)
                    if ta:
                        user_skill_terms.add(ta)

    # Rounds aggregate: count + latest outcome per job.
    if jobs:
        job_ids = [j.id for j in jobs]
        rounds_count_rows = (
            await db.execute(
                select(
                    InterviewRound.tracked_job_id,
                    func.count(InterviewRound.id),
                )
                .where(
                    InterviewRound.tracked_job_id.in_(job_ids),
                    InterviewRound.deleted_at.is_(None),
                )
                .group_by(InterviewRound.tracked_job_id)
            )
        ).all()
        counts_by_job = {row[0]: row[1] for row in rounds_count_rows}

        # Latest round outcome per job (by round_number desc, then created_at).
        latest_rounds = (
            await db.execute(
                # Two columns only — full rows carried every round's notes
                # and prep docs just to read the latest outcome.
                select(InterviewRound.tracked_job_id, InterviewRound.outcome)
                .where(
                    InterviewRound.tracked_job_id.in_(job_ids),
                    InterviewRound.deleted_at.is_(None),
                )
                .order_by(
                    InterviewRound.tracked_job_id,
                    InterviewRound.round_number.desc(),
                    InterviewRound.id.desc(),
                )
            )
        ).all()
        latest_by_job: dict[int, str] = {}
        for tj_id, outcome in latest_rounds:
            latest_by_job.setdefault(tj_id, outcome)

        # Per-job doc presence: does the user have a non-deleted resume /
        # cover_letter linked to each job? One grouped query, two booleans
        # per id. Anything other than these two doc types doesn't drive
        # row chips, so it's filtered out of the aggregation.
        from app.models.documents import GeneratedDocument

        doc_rows = (
            await db.execute(
                select(
                    GeneratedDocument.tracked_job_id,
                    GeneratedDocument.doc_type,
                )
                .where(
                    GeneratedDocument.tracked_job_id.in_(job_ids),
                    GeneratedDocument.deleted_at.is_(None),
                    GeneratedDocument.doc_type.in_(["resume", "cover_letter"]),
                )
                .distinct()
            )
        ).all()
        has_resume_by_job: dict[int, bool] = {}
        has_cover_letter_by_job: dict[int, bool] = {}
        for tj_id, dt in doc_rows:
            if dt == "resume":
                has_resume_by_job[tj_id] = True
            elif dt == "cover_letter":
                has_cover_letter_by_job[tj_id] = True
    else:
        counts_by_job = {}
        latest_by_job = {}
        has_resume_by_job = {}
        has_cover_letter_by_job = {}

    # Active applications by company — across ALL the user's jobs, not
    # just the filtered page, so the column is right under any filter.
    active_by_org: dict[int, list[dict]] = {}
    active_by_name: dict[str, list[dict]] = {}
    if jobs:
        active_rows = (
            await db.execute(
                select(
                    TrackedJob.id, TrackedJob.title, TrackedJob.status,
                    TrackedJob.organization_id, Organization.name,
                )
                .outerjoin(Organization, Organization.id == TrackedJob.organization_id)
                .where(
                    TrackedJob.user_id == user.id,
                    TrackedJob.deleted_at.is_(None),
                    TrackedJob.status.in_(ACTIVE_APPLICATION_STATUSES),
                )
            )
        ).all()
        for jid, jtitle, jstatus, oid, oname in active_rows:
            item = {"id": jid, "title": jtitle, "status": jstatus}
            if oid:
                active_by_org.setdefault(oid, []).append(item)
            key = _company_key(oname)
            if key:
                active_by_name.setdefault(key, []).append(item)

    def _same_company_active(j: TrackedJob) -> list[dict]:
        found: dict[int, dict] = {}
        for it in active_by_org.get(j.organization_id, []) if j.organization_id else []:
            found[it["id"]] = it
        name = org_meta.get(j.organization_id, (None, None))[0] if j.organization_id else None
        for it in active_by_name.get(_company_key(name), []) if name else []:
            found[it["id"]] = it
        found.pop(j.id, None)
        return list(found.values())[:10]

    # Indexed + memoized across all jobs: the same skill strings recur on
    # hundreds of postings, and a large catalog made the old per-term
    # substring loop millions of comparisons (see SkillTermIndex).
    from app.scoring.skill_index import SkillTermIndex

    _skill_is_matched = SkillTermIndex(user_skill_terms).matches

    out: list[TrackedJobSummary] = []
    for j in jobs:
        x = extracted[j.id]
        score = _json_num(x.fs_score)
        fit_score: Optional[int] = int(score) if score is not None else None
        red_flag_count = int(x.jda_rf or 0)
        jev_rec: Optional[str] = None
        jev_p: Optional[float] = None
        jev_veto = False
        if x.jda_engine == "jev" and x.jda_rec in ("go", "maybe", "no-go"):
            jev_rec = x.jda_rec
            jev_p = _json_num(x.jda_ap)
            jev_veto = str(x.jda_veto).lower() in ("true", "1")

        # Skill-match heatmap. Prefer the value denormalized onto
        # fit_summary at score time; only compute live for legacy jobs
        # that predate the denormalization (no stored skill_match_total).
        skill_match_pct: Optional[int] = None
        skill_match_have: Optional[int] = None
        skill_match_total: Optional[int] = None
        if _job_has_stored_skill_match(j):
            skill_match_total = _json_int(x.fs_smt)
            skill_match_have = _json_int(x.fs_smh)
            skill_match_pct = _json_int(x.fs_smp)
        else:
            req = j.required_skills if isinstance(j.required_skills, list) else None
            if req:
                normalized = [_norm(s) for s in req if str(s).strip()]
                normalized = [n for n in normalized if n]
                if normalized:
                    have = sum(1 for n in normalized if _skill_is_matched(n))
                    skill_match_total = len(normalized)
                    skill_match_have = have
                    skill_match_pct = (
                        int(round(100 * have / skill_match_total))
                        if skill_match_total
                        else None
                    )
        out.append(
            TrackedJobSummary(
                id=j.id,
                title=j.title,
                status=j.status,
                priority=j.priority,
                remote_policy=j.remote_policy,
                location=j.location,
                organization_id=j.organization_id,
                organization_name=org_meta[j.organization_id][0]
                if j.organization_id and j.organization_id in org_meta
                else None,
                organization_industry=org_meta[j.organization_id][1]
                if j.organization_id and j.organization_id in org_meta
                else None,
                date_applied=j.date_applied,
                date_discovered=j.date_discovered,
                updated_at=j.updated_at,
                rounds_count=counts_by_job.get(j.id, 0),
                latest_round_outcome=latest_by_job.get(j.id),
                salary_min=j.salary_min,
                salary_max=j.salary_max,
                salary_currency=j.salary_currency,
                experience_level=j.experience_level,
                experience_years_min=j.experience_years_min,
                experience_years_max=j.experience_years_max,
                employment_type=j.employment_type,
                fit_score=fit_score,
                red_flag_count=red_flag_count,
                skill_match_pct=skill_match_pct,
                skill_match_have=skill_match_have,
                skill_match_total=skill_match_total,
                has_resume=has_resume_by_job.get(j.id, False),
                has_cover_letter=has_cover_letter_by_job.get(j.id, False),
                jev_recommendation=jev_rec,
                jev_apply_probability=jev_p,
                jev_veto=jev_veto,
                same_company_active=_same_company_active(j),
            )
        )
    return out


@router.get("", response_model=list[TrackedJobSummary])
async def list_jobs(
    status: Optional[str] = Query(default=None, description="Filter to one status"),
    q: Optional[str] = Query(default=None, description="Prefix search on title"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[TrackedJobSummary]:
    return await _compute_job_summaries(db, user, status, q)


@router.get("/lite")
async def list_jobs_lite(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict]:
    """Every job as a tiny row (id, title, company, status, location,
    dates) — for pickers, the dashboard and the command palette, which
    need the whole list but none of the tracker's per-row enrichment."""
    rows = (
        await db.execute(
            select(
                TrackedJob.id,
                TrackedJob.title,
                Organization.name,
                TrackedJob.status,
                TrackedJob.location,
                TrackedJob.date_applied,
                TrackedJob.updated_at,
            )
            .outerjoin(Organization, Organization.id == TrackedJob.organization_id)
            .where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None))
            .order_by(TrackedJob.updated_at.desc())
        )
    ).all()
    return [
        {
            "id": r[0],
            "title": r[1],
            "organization_name": r[2],
            "status": r[3],
            "location": r[4],
            "date_applied": r[5],
            "updated_at": r[6],
        }
        for r in rows
    ]


@router.get("/tracker-view")
async def tracker_view(
    status: Optional[str] = Query(default=None, description="Filter to one status"),
    q: Optional[str] = Query(default=None, description="Prefix search on title"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Consolidated payload for the /jobs tracker page.

    Replaces three parallel HTTP calls (`/jobs`, `/jobs/counts`,
    `/preferences/job`) with one round-trip and one DB session. The
    tracker page used to fan out 4–5 simultaneous requests on mount,
    each grabbing its own pool connection; under retries that produced
    the ECONNRESET storm. Now: 1 HTTP call → 1 session → returns
    everything the page needs to render.

    Shape:
      {
        jobs:   list[TrackedJobSummary],
        counts: { counts: {status: int}, total: int },
        prefs:  JobPreferences | null
      }
    """
    from app.models.preferences import JobPreferences

    jobs = await _compute_job_summaries(db, user, status, q)

    count_rows = (
        await db.execute(
            select(TrackedJob.status, func.count(TrackedJob.id))
            .where(
                TrackedJob.user_id == user.id,
                TrackedJob.deleted_at.is_(None),
            )
            .group_by(TrackedJob.status)
        )
    ).all()
    counts_by_status: dict[str, int] = {s: int(n) for s, n in count_rows}

    prefs_row = (
        await db.execute(
            select(JobPreferences).where(
                JobPreferences.user_id == user.id,
                JobPreferences.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    prefs_dict = None
    if prefs_row is not None:
        # Serialize only the keys the tracker badges need so we don't
        # leak unrelated preference fields on every page load.
        prefs_dict = {
            "salary_acceptable_min": prefs_row.salary_acceptable_min,
            "salary_preferred_target": prefs_row.salary_preferred_target,
            "salary_currency": prefs_row.salary_currency,
            "willing_to_relocate": prefs_row.willing_to_relocate,
            "preferred_locations": prefs_row.preferred_locations,
            "remote_policies_acceptable": prefs_row.remote_policies_acceptable,
        }

    return {
        "jobs": [j.model_dump() for j in jobs],
        "counts": {
            "counts": counts_by_status,
            "total": sum(counts_by_status.values()),
        },
        "prefs": prefs_dict,
    }


# --- Tracked-job auto-close ------------------------------------------------
#
# Staleness rules (no update to the job within N days), each with the
# status the job moves to:
#   - pre-application (to_review, watching, interested) ≥60d → archived;
#     the posting has usually expired.
#   - active applications (applied … assessment) ≥90d → GHOSTED: three
#     months without any movement means the employer went silent. Kept
#     out of the archive so it stays in the outcome metrics (the
#     dashboard counts ghosted as lost).
#   - withdrawn ≥30d → archived (tidying). `lost` and `ghosted` are
#     deliberately NOT here: those stay as they are.
# Never touched: offer, won, lost, ghosted, not_interested, archived,
# in_progress.
_AUTO_CLOSE_RULES: tuple[tuple[str, int, tuple[str, ...], str], ...] = (
    ("not applied, idle ≥60d → archived", 60, ("to_review", "watching", "interested"), "archived"),
    (
        "applications with no activity ≥90d → ghosted",
        90,
        ("applied", "responded", "screening", "interviewing", "assessment"),
        "ghosted",
    ),
    ("withdrawn ≥30d → archived", 30, ("withdrawn",), "archived"),
)


class AutoArchivePreviewOut(BaseModel):
    """How many jobs each staleness rule would catch, plus a small sample
    of titles for confirmation. Returned by both preview and execute so
    the UI can re-render the same shape after the action completes."""

    candidates_by_bucket: dict[str, int]
    total: int
    sample_titles: list[str]
    archived: int = 0  # 0 on preview, actual count on execute
    ghosted: int = 0  # 0 on preview, applications closed as ghosted on execute


def _auto_archive_cutoff(days: int) -> datetime:
    return datetime.now(tz=timezone.utc) - timedelta(days=days)


async def _collect_auto_archive_candidates(
    db: AsyncSession, user_id: int
) -> dict[str, tuple[str, list[TrackedJob]]]:
    """{rule_label: (target_status, [jobs…])} for every staleness rule.
    Respects soft-delete."""
    out: dict[str, tuple[str, list[TrackedJob]]] = {}
    for label, days, statuses, target in _AUTO_CLOSE_RULES:
        rows = (
            await db.execute(
                select(TrackedJob).where(
                    TrackedJob.user_id == user_id,
                    TrackedJob.deleted_at.is_(None),
                    TrackedJob.status.in_(statuses),
                    TrackedJob.updated_at < _auto_archive_cutoff(days),
                )
            )
        ).scalars().all()
        out[label] = (target, list(rows))
    return out


@router.get("/auto-archive/preview", response_model=AutoArchivePreviewOut)
async def auto_archive_preview(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AutoArchivePreviewOut:
    """Read-only preview — how many jobs would be archived right now."""
    by_bucket = await _collect_auto_archive_candidates(db, user.id)
    counts = {label: len(rows) for label, (_t, rows) in by_bucket.items()}
    total = sum(counts.values())
    sample: list[str] = []
    for _t, rows in by_bucket.values():
        for j in rows[:5]:
            sample.append(j.title)
            if len(sample) >= 10:
                break
        if len(sample) >= 10:
            break
    return AutoArchivePreviewOut(
        candidates_by_bucket=counts,
        total=total,
        sample_titles=sample,
        archived=0,
    )


@router.post("/auto-archive", response_model=AutoArchivePreviewOut)
async def auto_archive_execute(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> AutoArchivePreviewOut:
    """Execute the sweep — move every stale row to its rule's status
    (archived, or ghosted for stale active applications) and emit a
    status-change ApplicationEvent saying why."""
    by_bucket = await _collect_auto_archive_candidates(db, user.id)
    counts = {label: len(rows) for label, (_t, rows) in by_bucket.items()}
    total = sum(counts.values())
    sample: list[str] = []
    archived = ghosted = 0
    now = datetime.now(tz=timezone.utc)
    for label, (target, rows) in by_bucket.items():
        for j in rows:
            prev_status = j.status
            j._status_source = "auto_archive"  # type: ignore[attr-defined]
            j.status = target
            verb = "Auto-closed as ghosted" if target == "ghosted" else "Auto-archived"
            db.add(
                ApplicationEvent(
                    tracked_job_id=j.id,
                    event_type="status_change",
                    event_date=now,
                    details_md=(
                        f"{verb} from `{prev_status}` ({label}) — "
                        "no activity within the staleness window."
                    ),
                )
            )
            if target == "ghosted":
                ghosted += 1
            else:
                archived += 1
            if len(sample) < 10:
                sample.append(j.title)
    if archived or ghosted:
        await db.commit()
    return AutoArchivePreviewOut(
        candidates_by_bucket=counts,
        total=total,
        sample_titles=sample,
        archived=archived,
        ghosted=ghosted,
    )


@router.post(
    "",
    response_model=TrackedJobOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_job(
    payload: TrackedJobIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TrackedJob:
    data = payload.model_dump(exclude_unset=True)
    data["status"] = _validate_status(data.get("status")) or "to_review"
    data["priority"] = _validate_simple(
        data.get("priority"), PRIORITIES, "priority"
    )
    data["remote_policy"] = _validate_simple(
        data.get("remote_policy"), REMOTE_POLICIES, "remote_policy"
    )
    if "date_discovered" not in data:
        data["date_discovered"] = date.today()

    # Same-URL dedup. Block import rather than enrich the existing row —
    # the user controls the existing job and we don't want to surprise-
    # update its fields.
    existing = await _find_existing_job_by_url(db, user.id, data.get("source_url"))
    if existing is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "A job with this URL is already tracked.",
                "existing_job_id": existing.id,
                "existing_title": existing.title,
            },
        )

    job = TrackedJob(user_id=user.id, **data)
    job._status_source = "user"  # type: ignore[attr-defined]  (status history)
    db.add(job)
    await db.flush()

    # Every new job starts with a status event — useful for the activity feed.
    db.add(
        ApplicationEvent(
            tracked_job_id=job.id,
            event_type="note",
            event_date=datetime.now(tz=timezone.utc),
            details_md=f"Created with status `{job.status}`.",
        )
    )
    # Compute the deterministic fit score before commit so the row is
    # surfaced with a real number on first list-jobs.
    result = await compute_fit_score(db, user, job)
    apply_fit_score_to_job(job, result)
    await db.commit()
    await db.refresh(job)

    org_names = await _org_names_for(
        db, {job.organization_id} if job.organization_id else set()
    )
    job.organization_name = org_names.get(job.organization_id)  # type: ignore[attr-defined]
    return job


@router.get("/{job_id:int}", response_model=TrackedJobOut)
async def get_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TrackedJob:
    job = await _get_owned_job(db, job_id, user.id)
    org_names = await _org_names_for(
        db, {job.organization_id} if job.organization_id else set()
    )
    job.organization_name = org_names.get(job.organization_id)  # type: ignore[attr-defined]
    return job


@router.get("/{job_id:int}/posting-preview")
@long_running
async def posting_preview(
    job_id: int,
    refresh: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Server-side fetch of the job's apply link for the detail page:
    readable text, whether the site allows framing, and the work-
    arrangement wording found (remote / hybrid / on-site). See
    app/skills/posting_preview.py."""
    from app.skills import posting_preview as pp

    job = await _get_owned_job(db, job_id, user.id)
    url = (job.source_url or "").strip()
    # Release the pooled connection before the (slow) outbound fetch.
    await db.commit()
    if not url:
        raise HTTPException(status_code=404, detail="This job has no posting URL.")
    if refresh:
        pp.invalidate(url)
    try:
        out = await pp.fetch_preview(url)
    except pp.PreviewError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {**out, "job_remote_policy": job.remote_policy}


@router.get("/human-help")
async def list_human_help(
    resolved_only: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Jobs with an awaiting-human request: status=awaiting_human, or a
    resolution written (kept whatever the status). For agents (MCP
    list_human_help) to find answers before retrying."""
    has_res = and_(
        TrackedJob.awaiting_human_resolution.isnot(None),
        TrackedJob.awaiting_human_resolution != "",
    )
    cond = has_res if resolved_only else or_(TrackedJob.status == "awaiting_human", has_res)
    rows = (
        await db.execute(
            select(
                TrackedJob.id, TrackedJob.title, TrackedJob.status, TrackedJob.organization_id,
                TrackedJob.awaiting_human_reason, TrackedJob.awaiting_human_resolution,
                TrackedJob.updated_at,
            )
            .where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None), cond)
            .order_by(TrackedJob.updated_at.desc())
            .limit(500)
        )
    ).all()
    org_names = await _org_names_for(db, {r.organization_id for r in rows if r.organization_id})
    return {
        "jobs": [
            {
                "job_id": r.id,
                "title": r.title,
                "organization_name": org_names.get(r.organization_id),
                "status": r.status,
                "reason": r.awaiting_human_reason,
                "resolution": r.awaiting_human_resolution,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            }
            for r in rows
        ]
    }


@router.get("/{job_id:int}/posting-snapshot")
@long_running
async def posting_snapshot(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> Response:
    """The posting rendered as the site serves it — for boards that refuse
    to be framed (LinkedIn & co). The page's own HTML with <base> pointing
    at the original site, delivered under a CSP sandbox (opaque origin: its
    scripts can't use the session or call this API). See
    app/skills/posting_preview.py."""
    from html import escape as _html_escape

    from fastapi.responses import HTMLResponse

    from app.skills import posting_preview as pp

    job = await _get_owned_job(db, job_id, user.id)
    url = (job.source_url or "").strip()
    await db.commit()  # release the connection before the outbound fetch
    if not url:
        raise HTTPException(status_code=404, detail="This job has no posting URL.")
    try:
        html, _final = await pp.snapshot(url)
    except pp.PreviewError as exc:
        html = (
            "<!doctype html><meta charset=utf-8><body style='font:14px system-ui;padding:16px'>"
            f"Couldn't render the posting: {_html_escape(str(exc))}</body>"
        )
    return HTMLResponse(
        html,
        headers={
            "Content-Security-Policy": pp.SNAPSHOT_CSP,
            "Cache-Control": "private, max-age=300",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


@router.put("/{job_id:int}", response_model=TrackedJobOut)
async def update_job(
    job_id: int,
    payload: TrackedJobUpdate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TrackedJob:
    # Retry on transient MySQL deadlocks. The review flow fires status
    # PUTs back-to-back and the parallel queue worker can be writing the
    # same tracked_jobs rows (fit-score, enrichment); occasionally two
    # transactions deadlock. MySQL rolls one back — re-running it in a
    # fresh transaction succeeds. Re-fetch the job each attempt so we
    # work from clean post-rollback state.
    for attempt in range(3):
        try:
            return await _update_job_once(db, job_id, payload, user)
        except Exception as exc:
            if _is_deadlock(exc) and attempt < 2:
                await db.rollback()
                await asyncio.sleep(0.05 * (attempt + 1))
                continue
            raise


async def _update_job_once(
    db: AsyncSession,
    job_id: int,
    payload: TrackedJobUpdate,
    user: User,
    status_source: str = "user",
) -> TrackedJob:
    job = await _get_owned_job(db, job_id, user.id)
    data = payload.model_dump(exclude_unset=True)

    _validate_status(data.get("status"))
    if data.get("priority") is not None:
        _validate_simple(data["priority"], PRIORITIES, "priority")
    if data.get("remote_policy") is not None:
        _validate_simple(data["remote_policy"], REMOTE_POLICIES, "remote_policy")

    prior_status = job.status
    prior_resolution = (job.awaiting_human_resolution or "").strip()
    job._status_source = status_source  # type: ignore[attr-defined]  (status history)
    for k, v in data.items():
        setattr(job, k, v)

    # Auto-emit an ApplicationEvent on status transitions so the activity feed
    # has an audit trail without the user having to log anything by hand.
    flipped_to_interested = False
    flipped_to_not_interested = False
    if "status" in data and data["status"] != prior_status:
        db.add(
            ApplicationEvent(
                tracked_job_id=job.id,
                event_type=_status_to_event_type(data["status"]),
                event_date=datetime.now(tz=timezone.utc),
                details_md=f"Status changed: `{prior_status}` → `{data['status']}`.",
            )
        )
        # Convenience: the first move into `applied` stamps date_applied if
        # the user hasn't already set it.
        if data["status"] == "applied" and job.date_applied is None:
            job.date_applied = date.today()
        if (
            data["status"] in {"won", "lost", "withdrawn", "ghosted", "archived", "not_interested"}
            and job.date_closed is None
        ):
            job.date_closed = date.today()
        flipped_to_interested = data["status"] == "interested"
        flipped_to_not_interested = data["status"] == "not_interested"

    # Recompute deterministic fit_score on every update — the cost is a
    # few small selects, and stale scores were a regular foot-gun before.
    # Skip when the only change is a status transition (no scoring inputs
    # changed) for a tiny perf win.
    scoring_fields = {
        "title", "job_description", "location", "remote_policy",
        "salary_min", "salary_max", "experience_level", "experience_years_min",
        "experience_years_max", "employment_type", "education_required",
        "required_skills", "nice_to_have_skills", "organization_id",
    }
    if scoring_fields & set(data.keys()):
        result = await compute_fit_score(db, user, job)
        apply_fit_score_to_job(job, result)

    # On the first flip to `interested`, queue follow-up Companion
    # tasks (org_research if the org isn't enriched, prep if there's
    # no existing prep row). These were previously fired on fetch but
    # the user only really needs them once they decide to pursue.
    if flipped_to_interested:
        from app.skills.queue_worker import enqueue_interested_followups
        await enqueue_interested_followups(db, job)
        # Workflow: an interested job may need documents, then auto-apply.
        from app.skills.workflow import kick

        kick(user.id, "tailor", "apply")

    # Flipping to `not_interested` drops any still-queued score/prep
    # Companion tasks for this job — no point burning Claude budget
    # analyzing a job the user has ruled out.
    if flipped_to_not_interested:
        from app.skills.queue_worker import cancel_pending_tasks_for_job
        await cancel_pending_tasks_for_job(db, job)

    await db.commit()
    await db.refresh(job)

    # Resolving an auto-apply awaiting-human request (a new resolution while
    # the job is still awaiting human) queues another attempt at the back of
    # the auto-apply queue — the run reads the resolution.
    new_resolution = (job.awaiting_human_resolution or "").strip()
    if "awaiting_human_resolution" in data and new_resolution and new_resolution != prior_resolution:
        from app.api.v1.autoapply import requeue_after_resolution
        if await requeue_after_resolution(db, user, job):
            await db.refresh(job)

    org_names = await _org_names_for(
        db, {job.organization_id} if job.organization_id else set()
    )
    job.organization_name = org_names.get(job.organization_id)  # type: ignore[attr-defined]
    return job


# --- Bulk status change with undo --------------------------------------------
#
# The tracker's multi-select "Status" action goes through here so each run
# records what it changed: per job, the status and the two dates a status
# change can stamp (date_applied, date_closed). Undo restores exactly those,
# and only on jobs still at the bulk target (a job edited since is left
# alone). Kept in memory, last _UNDO_KEEP runs per user — a restart clears
# it. Side effects of the original change that aren't fields (queued
# follow-up research on `interested`, cancelled queued tasks on
# `not_interested`) are not reversed.

_UNDO_KEEP = 10
_BULK_UNDO: dict[int, list[dict[str, Any]]] = {}


class BulkStatusIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=5000)
    status: str


def _undo_summary(op: dict[str, Any]) -> dict[str, Any]:
    prior: dict[str, int] = {}
    for b in op["before"]:
        prior[b["status"]] = prior.get(b["status"], 0) + 1
    return {
        "op_id": op["op_id"],
        "at": op["at"],
        "status": op["status"],
        "count": len(op["before"]),
        "prior_status_counts": prior,
    }


@router.post("/bulk-status")
@long_running
async def bulk_change_status(
    payload: BulkStatusIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Set `status` on every listed job (same side effects as a single
    PUT) and remember the previous values so the run can be undone."""
    return await bulk_set_status(db, user, payload.ids, payload.status)


async def bulk_set_status(
    db: AsyncSession, user: User, ids: list[int], status: str, source: str = "user"
) -> dict:
    """bulk_change_status for internal callers (the workflow engine);
    `source` tags the status history. Undoable from the tracker."""
    import uuid as _uuid

    payload = BulkStatusIn(ids=ids, status=status)
    _validate_status(payload.status)
    rows = (
        await db.execute(
            select(TrackedJob.id, TrackedJob.status, TrackedJob.date_applied, TrackedJob.date_closed)
            .where(
                TrackedJob.id.in_(set(payload.ids)),
                TrackedJob.user_id == user.id,
                TrackedJob.deleted_at.is_(None),
            )
        )
    ).all()
    await db.commit()
    before: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    unchanged = 0
    for jid, st, d_applied, d_closed in rows:
        if st == payload.status:
            unchanged += 1
            continue
        try:
            for attempt in range(3):
                try:
                    await _update_job_once(db, jid, TrackedJobUpdate(status=payload.status), user, source)
                    break
                except Exception as exc:
                    if _is_deadlock(exc) and attempt < 2:
                        await db.rollback()
                        await asyncio.sleep(0.05 * (attempt + 1))
                        continue
                    raise
        except Exception as exc:  # noqa: BLE001 — one bad row mustn't stop the rest
            await db.rollback()
            failed.append({"id": jid, "error": f"{type(exc).__name__}: {exc}"[:300]})
            continue
        before.append({
            "id": jid,
            "status": st,
            "date_applied": d_applied.isoformat() if d_applied else None,
            "date_closed": d_closed.isoformat() if d_closed else None,
        })
    op = None
    if before:
        op = {
            "op_id": _uuid.uuid4().hex[:10],
            "at": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
            "status": payload.status,
            "before": before,
        }
        stack = _BULK_UNDO.setdefault(user.id, [])
        stack.append(op)
        del stack[:-_UNDO_KEEP]
    return {
        "op_id": op["op_id"] if op else None,
        "updated": len(before),
        "unchanged": unchanged,
        "not_found": len(set(payload.ids)) - len(rows),
        "failed": failed,
    }


@router.get("/bulk-undo")
async def list_bulk_undo(user: User = Depends(get_current_user)) -> dict:
    """Undoable bulk status runs, newest first."""
    return {"ops": [_undo_summary(op) for op in reversed(_BULK_UNDO.get(user.id, []))]}


@router.post("/bulk-undo/{op_id}")
@long_running
async def undo_bulk_change(
    op_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Restore each job of a bulk run to its previous status and dates —
    only jobs still at the run's target status."""
    stack = _BULK_UNDO.get(user.id, [])
    op = next((o for o in stack if o["op_id"] == op_id), None)
    if op is None:
        raise HTTPException(
            status_code=404,
            detail="That bulk change can't be undone any more (too old, already undone, or the server restarted).",
        )
    by_id = {b["id"]: b for b in op["before"]}
    jobs = (
        await db.execute(
            select(TrackedJob).where(
                TrackedJob.id.in_(by_id.keys()),
                TrackedJob.user_id == user.id,
                TrackedJob.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    restored = changed_since = 0
    now = datetime.now(tz=timezone.utc)
    undone_ids: list[int] = []
    for job in jobs:
        b = by_id[job.id]
        if job.status != op["status"]:
            changed_since += 1
            continue
        job._status_source = "undo"  # type: ignore[attr-defined]
        job.status = b["status"]
        undone_ids.append(job.id)
        job.date_applied = date.fromisoformat(b["date_applied"]) if b["date_applied"] else None
        job.date_closed = date.fromisoformat(b["date_closed"]) if b["date_closed"] else None
        db.add(
            ApplicationEvent(
                tracked_job_id=job.id,
                event_type="note",
                event_date=now,
                details_md=f"Undid bulk status change: `{op['status']}` → back to `{b['status']}`.",
            )
        )
        restored += 1
    if undone_ids:
        # The bulk change didn't really happen: keep its history rows for
        # the record, but stop counting them as stages reached.
        from app.models.jobs import JobStatusChange

        await db.execute(
            update(JobStatusChange)
            .where(
                JobStatusChange.tracked_job_id.in_(undone_ids),
                JobStatusChange.to_status == op["status"],
                JobStatusChange.changed_at >= datetime.fromisoformat(op["at"]) - timedelta(seconds=5),
                JobStatusChange.source.in_(("user", "workflow")),
            )
            .values(undone=True)
            .execution_options(synchronize_session=False)
        )
    await db.commit()
    stack.remove(op)
    return {
        "restored": restored,
        "changed_since": changed_since,
        "missing": len(by_id) - len(jobs),
    }


def _status_to_event_type(status: str) -> str:
    """Best-fit mapping from status → event_type for the activity feed."""
    return {
        "applied": "applied",
        "responded": "responded",
        "screening": "phone_screen",
        "interviewing": "interview_scheduled",
        "assessment": "assessment_assigned",
        "offer": "offer_received",
        "won": "offer_accepted",
        "lost": "rejection",
        "withdrawn": "withdrawal",
        "ghosted": "note",
        "archived": "note",
        "watching": "note",
        "interested": "note",
        "not_interested": "note",
        "to_review": "note",
        "awaiting_human": "note",
        "reviewed": "note",
    }.get(status, "note")




@router.delete("/{job_id:int}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_job(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    job = await _get_owned_job(db, job_id, user.id)
    job.deleted_at = datetime.now(tz=timezone.utc)
    await db.commit()


class ReviewQueueOut(BaseModel):
    """Shape for the Review Queue — jobs whose status is still `to_review`.
    Sorted FIFO by `date_discovered` then `id` so the oldest unreviewed job
    is first. Every entry is the id, title, and org name — enough for the
    list view and for the review flow's "Next → " navigation."""

    total: int
    ids: list[int]
    items: list[dict]


async def _queue_by_status(
    db: AsyncSession, user_id: int, status_value: str
) -> ReviewQueueOut:
    """Shared worker for status-filtered queue endpoints (review + apply).
    Sorted FIFO by `date_discovered` then `id` so the oldest job is first."""
    stmt = (
        select(TrackedJob)
        .where(
            TrackedJob.user_id == user_id,
            TrackedJob.deleted_at.is_(None),
            TrackedJob.status == status_value,
        )
        # MySQL has no NULLS LAST / NULLS FIRST syntax. `col.is_(None)`
        # compiles to `col IS NULL`, which evaluates to 0/1 at sort time;
        # putting it first with ASC pushes nulls to the bottom portably.
        .order_by(
            TrackedJob.date_discovered.is_(None),
            TrackedJob.date_discovered.asc(),
            TrackedJob.id.asc(),
        )
    )
    rows = list((await db.execute(stmt)).scalars().all())
    org_ids = {r.organization_id for r in rows if r.organization_id}
    org_names = await _org_names_for(db, org_ids)
    items = [
        {
            "id": r.id,
            "title": r.title,
            "organization_id": r.organization_id,
            "organization_name": org_names.get(r.organization_id) if r.organization_id else None,
            "location": r.location,
            "date_discovered": r.date_discovered.isoformat() if r.date_discovered else None,
            "fit_score": (r.fit_summary or {}).get("score") if isinstance(r.fit_summary, dict) else None,
        }
        for r in rows
    ]
    return ReviewQueueOut(
        total=len(rows),
        ids=[r.id for r in rows],
        items=items,
    )


@router.get("/review-queue", response_model=ReviewQueueOut)
async def review_queue(
    scored_only: bool = Query(
        default=False,
        description="Only include jobs that already have a fit score",
    ),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewQueueOut:
    """Drives the `/jobs/review` page and the "Next → " navigation on
    the detail page.

    `scored_only=true` drops rows without a fit score (fit_summary.score)
    so the user can work through analyzed jobs first and let the queue
    worker catch up on the rest.

    Returns two cohorts merged into one list:
      * `status=to_review` — fresh, never triaged. Always sorted first.
      * `status=reviewed`  — jobs the user explicitly skipped via the
        "Skip" button. They cycle back to the END of the queue rather
        than disappearing, because the user typically skips when
        they're waiting on something (re-running JD analysis, deciding
        later) and wants to see the job again after working through
        the fresh ones.

    Within each cohort, FIFO by date_discovered then id.

    Items carry their `status` so the frontend can render skipped rows
    with a muted style. `total` is the union count (everything in the
    queue, fresh + skipped) — both cohorts genuinely need attention,
    just at different priorities.
    """
    from sqlalchemy import case

    status_priority = case(
        (TrackedJob.status == "to_review", 0),
        (TrackedJob.status == "reviewed", 1),
        else_=2,
    )

    stmt = (
        select(TrackedJob)
        .options(
            # Only the columns the queue item renders — never the full row
            # (job_description Text etc.). This endpoint is hit on every job
            # page in the review flow, so the heavy payload was a real drag.
            load_only(
                TrackedJob.title,
                TrackedJob.organization_id,
                TrackedJob.location,
                TrackedJob.date_discovered,
                TrackedJob.status,
            )
        )
        .where(
            TrackedJob.user_id == user.id,
            TrackedJob.deleted_at.is_(None),
            TrackedJob.status.in_(("to_review", "reviewed")),
        )
        .order_by(
            status_priority,
            TrackedJob.date_discovered.is_(None),
            TrackedJob.date_discovered.asc(),
            TrackedJob.id.asc(),
        )
    )
    # Only the fit score out of the fit_summary JSON (read in SQL).
    rows, scores = [], {}
    for r, sc in (await db.execute(stmt.add_columns(TrackedJob.fit_summary["score"].as_string()))).all():
        rows.append(r)
        n = _json_num(sc)
        scores[r.id] = int(n) if n is not None and n == int(n) else n
    if scored_only:
        # Filter on the score read above (keeps this portable).
        rows = [
            r for r in rows
            if scores[r.id] is not None
        ]
    org_ids = {r.organization_id for r in rows if r.organization_id}
    org_names = await _org_names_for(db, org_ids)
    items = [
        {
            "id": r.id,
            "title": r.title,
            "organization_id": r.organization_id,
            "organization_name": (
                org_names.get(r.organization_id) if r.organization_id else None
            ),
            "location": r.location,
            "date_discovered": (
                r.date_discovered.isoformat() if r.date_discovered else None
            ),
            "fit_score": scores[r.id],
            "status": r.status,
        }
        for r in rows
    ]
    return ReviewQueueOut(
        total=len(rows),
        ids=[r.id for r in rows],
        items=items,
    )


@router.get("/apply-queue", response_model=ReviewQueueOut)
async def apply_queue(
    scored_only: bool = Query(
        default=False,
        description="Only include jobs that already have a fit score",
    ),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ReviewQueueOut:
    """Drives the `/jobs/apply` page and the apply-flow "Next →" nav.
    `scored_only=true` drops rows without a fit score (see review_queue).

    Returns two cohorts in one list:
      * `status=in_progress` — applications the user started (clicked
        Apply) but didn't confirm Applied/Not interested on yet. These
        sort FIRST because they're loose-ended work: an open tab,
        possibly half-filled forms. Finishing them is higher priority
        than starting new ones.
      * `status=interested` — triaged-as-worth-pursuing but not started.

    Items carry their `status` plus `has_resume` / `has_cover_letter`
    so the frontend can badge doc readiness. Within each cohort, jobs
    whose tailored documents are already generated sort first (missing
    one doc → next, missing both → last), then FIFO by date_discovered
    then id — so the user applies with ready documents while the queue
    worker catches up on the rest.
    """
    from sqlalchemy import case

    status_priority = case(
        (TrackedJob.status == "in_progress", 0),
        (TrackedJob.status == "interested", 1),
        else_=2,
    )

    stmt = (
        select(TrackedJob)
        .options(
            # Narrow columns only — see review_queue. Hit on every job page
            # in the apply flow, so the full-row payload mattered.
            load_only(
                TrackedJob.title,
                TrackedJob.organization_id,
                TrackedJob.location,
                TrackedJob.date_discovered,
                TrackedJob.status,
            )
        )
        .where(
            TrackedJob.user_id == user.id,
            TrackedJob.deleted_at.is_(None),
            TrackedJob.status.in_(("in_progress", "interested")),
        )
        .order_by(
            status_priority,
            TrackedJob.date_discovered.is_(None),
            TrackedJob.date_discovered.asc(),
            TrackedJob.id.asc(),
        )
    )
    # Only the fit score out of the fit_summary JSON (read in SQL).
    rows, scores = [], {}
    for r, sc in (await db.execute(stmt.add_columns(TrackedJob.fit_summary["score"].as_string()))).all():
        rows.append(r)
        n = _json_num(sc)
        scores[r.id] = int(n) if n is not None and n == int(n) else n
    if scored_only:
        rows = [
            r for r in rows
            if scores[r.id] is not None
        ]

    # Document-readiness ranking: jobs whose tailored resume + cover
    # letter are already generated sort FIRST within their status cohort;
    # jobs missing one doc come next; jobs missing both come last — so
    # the user works through ready applications while the queue worker
    # generates documents for the rest. "Ready" = a non-deleted doc of
    # that type with a non-empty body (a placeholder still generating
    # doesn't count).
    from app.models.documents import GeneratedDocument as _GD

    docs_by_job: dict[int, set[str]] = {}
    if rows:
        doc_rows = (
            await db.execute(
                select(_GD.tracked_job_id, _GD.doc_type)
                .where(
                    _GD.tracked_job_id.in_([r.id for r in rows]),
                    _GD.deleted_at.is_(None),
                    _GD.doc_type.in_(("resume", "cover_letter")),
                    func.coalesce(func.length(func.trim(_GD.content_md)), 0) > 0,
                )
                .distinct()
            )
        ).all()
        for tj_id, dt in doc_rows:
            docs_by_job.setdefault(tj_id, set()).add(dt)

    _status_rank = {"in_progress": 0, "interested": 1}
    # Python's sort is stable, so the SQL FIFO (date_discovered, id)
    # order is preserved within each (status, readiness) tier.
    rows.sort(
        key=lambda r: (
            _status_rank.get(r.status, 2),
            2 - len(docs_by_job.get(r.id, ())),
        )
    )

    org_ids = {r.organization_id for r in rows if r.organization_id}
    org_names = await _org_names_for(db, org_ids)
    items = [
        {
            "id": r.id,
            "title": r.title,
            "organization_id": r.organization_id,
            "organization_name": (
                org_names.get(r.organization_id) if r.organization_id else None
            ),
            "location": r.location,
            "date_discovered": (
                r.date_discovered.isoformat() if r.date_discovered else None
            ),
            "fit_score": scores[r.id],
            "status": r.status,
            "has_resume": "resume" in docs_by_job.get(r.id, ()),
            "has_cover_letter": "cover_letter" in docs_by_job.get(r.id, ()),
        }
        for r in rows
    ]
    return ReviewQueueOut(
        total=len(rows),
        ids=[r.id for r in rows],
        items=items,
    )


# --- ApplicationEvents (activity feed) --------------------------------------

@router.get("/{job_id:int}/events", response_model=list[ApplicationEventOut])
async def list_events(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[ApplicationEvent]:
    await _get_owned_job(db, job_id, user.id)
    stmt = (
        select(ApplicationEvent)
        .where(ApplicationEvent.tracked_job_id == job_id)
        .order_by(ApplicationEvent.event_date.desc(), ApplicationEvent.id.desc())
    )
    return list((await db.execute(stmt)).scalars().all())


@router.post(
    "/{job_id:int}/events",
    response_model=ApplicationEventOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_event(
    job_id: int,
    payload: ApplicationEventIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ApplicationEvent:
    await _get_owned_job(db, job_id, user.id)
    ev = ApplicationEvent(
        tracked_job_id=job_id,
        event_type=payload.event_type,
        event_date=payload.event_date or datetime.now(tz=timezone.utc),
        details_md=payload.details_md,
        related_round_id=payload.related_round_id,
    )
    db.add(ev)
    await db.commit()
    await db.refresh(ev)
    return ev


# --- InterviewRounds --------------------------------------------------------

@router.get("/{job_id:int}/rounds", response_model=list[InterviewRoundOut])
async def list_rounds(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[InterviewRound]:
    await _get_owned_job(db, job_id, user.id)
    stmt = (
        select(InterviewRound)
        .where(
            InterviewRound.tracked_job_id == job_id,
            InterviewRound.deleted_at.is_(None),
        )
        .order_by(InterviewRound.round_number.asc(), InterviewRound.id.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


@router.post(
    "/{job_id:int}/rounds",
    response_model=InterviewRoundOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_round(
    job_id: int,
    payload: InterviewRoundIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewRound:
    await _get_owned_job(db, job_id, user.id)
    data = payload.model_dump(exclude_unset=True)
    data.setdefault("outcome", "pending")
    rnd = InterviewRound(tracked_job_id=job_id, **data)
    db.add(rnd)
    await db.commit()
    await db.refresh(rnd)
    return rnd


async def _get_owned_round(
    db: AsyncSession, round_id: int, job_id: int, user_id: int
) -> InterviewRound:
    # Validate the round belongs to the user's job.
    await _get_owned_job(db, job_id, user_id)
    stmt = select(InterviewRound).where(
        InterviewRound.id == round_id,
        InterviewRound.tracked_job_id == job_id,
        InterviewRound.deleted_at.is_(None),
    )
    rnd = (await db.execute(stmt)).scalar_one_or_none()
    if rnd is None:
        raise HTTPException(status_code=404, detail="Interview round not found")
    return rnd


@router.put("/{job_id:int}/rounds/{round_id:int}", response_model=InterviewRoundOut)
async def update_round(
    job_id: int,
    round_id: int,
    payload: InterviewRoundIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewRound:
    rnd = await _get_owned_round(db, round_id, job_id, user.id)
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(rnd, k, v)
    await db.commit()
    await db.refresh(rnd)
    return rnd


@router.delete(
    "/{job_id:int}/rounds/{round_id:int}", status_code=http_status.HTTP_204_NO_CONTENT
)
async def delete_round(
    job_id: int,
    round_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    rnd = await _get_owned_round(db, round_id, job_id, user.id)
    rnd.deleted_at = datetime.now(tz=timezone.utc)
    await db.commit()


# --- InterviewArtifacts -----------------------------------------------------

def _validate_artifact_kind(v: str) -> str:
    if v not in ARTIFACT_KINDS:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown artifact kind '{v}'. Allowed: {sorted(ARTIFACT_KINDS)}",
        )
    return v


async def _get_owned_artifact(
    db: AsyncSession, artifact_id: int, job_id: int, user_id: int
) -> InterviewArtifact:
    await _get_owned_job(db, job_id, user_id)
    stmt = select(InterviewArtifact).where(
        InterviewArtifact.id == artifact_id,
        InterviewArtifact.tracked_job_id == job_id,
        InterviewArtifact.deleted_at.is_(None),
    )
    art = (await db.execute(stmt)).scalar_one_or_none()
    if art is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


@router.get("/{job_id:int}/artifacts", response_model=list[InterviewArtifactOut])
async def list_artifacts(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[InterviewArtifact]:
    await _get_owned_job(db, job_id, user.id)
    stmt = (
        select(InterviewArtifact)
        .where(
            InterviewArtifact.tracked_job_id == job_id,
            InterviewArtifact.deleted_at.is_(None),
        )
        .order_by(InterviewArtifact.created_at.desc(), InterviewArtifact.id.desc())
    )
    return list((await db.execute(stmt)).scalars().all())


@router.post(
    "/{job_id:int}/artifacts",
    response_model=InterviewArtifactOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def create_artifact(
    job_id: int,
    payload: InterviewArtifactIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewArtifact:
    await _get_owned_job(db, job_id, user.id)
    _validate_artifact_kind(payload.kind)
    if payload.interview_round_id is not None:
        await _get_owned_round(db, payload.interview_round_id, job_id, user.id)
    data = payload.model_dump(exclude_unset=True)
    art = InterviewArtifact(tracked_job_id=job_id, **data)
    db.add(art)
    await db.commit()
    await db.refresh(art)
    return art


@router.put(
    "/{job_id:int}/artifacts/{artifact_id:int}",
    response_model=InterviewArtifactOut,
)
async def update_artifact(
    job_id: int,
    artifact_id: int,
    payload: InterviewArtifactIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewArtifact:
    art = await _get_owned_artifact(db, artifact_id, job_id, user.id)
    _validate_artifact_kind(payload.kind)
    if payload.interview_round_id is not None:
        await _get_owned_round(db, payload.interview_round_id, job_id, user.id)
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(art, k, v)
    await db.commit()
    await db.refresh(art)
    return art


@router.delete(
    "/{job_id:int}/artifacts/{artifact_id:int}",
    status_code=http_status.HTTP_204_NO_CONTENT,
)
async def delete_artifact(
    job_id: int,
    artifact_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    art = await _get_owned_artifact(db, artifact_id, job_id, user.id)
    art.deleted_at = datetime.now(tz=timezone.utc)
    await db.commit()


# --- Interview prep / retrospective skills ----------------------------------

_INTERVIEW_PREP_PROMPT = """You are preparing the user for an interview round.
Pull what you need from the API — job description, JD analysis, their skills /
work history, company research, any existing prep notes. Then draft a prep
doc.

Environment: $JSP_API_BASE_URL and $JSP_API_TOKEN (bearer).
Useful calls:
  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/api/v1/jobs/{job_id}"
  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/api/v1/jobs/{job_id}/rounds"
  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/api/v1/history/skills"
  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/api/v1/history/work"
  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/api/v1/organizations/$ORG_ID"

Target round
------------
job_id: {job_id}
round_id: {round_id}
round_number: {round_number}
round_type: {round_type}
scheduled_at: {scheduled_at}
format: {format_}
existing prep_notes_md:
---
{prep_notes_md}
---

Return ONE JSON object, no prose, no markdown fences:

{{
  "prep_doc_md": string,        // the full prep doc the user will read
  "focus_areas": string[],      // 3-6 bullet points — concrete topics to drill
  "likely_questions": string[], // 5-10 realistic questions they should prep for
  "stories_to_tell": string[],  // bullet points referencing specific history
                                // entries ("the Acme rewrite", not "a rewrite")
  "questions_to_ask": string[], // smart questions the user should ask them
  "warning": string | null      // concrete gaps or concerns, or null
}}
"""


_INTERVIEW_RETRO_PROMPT = """You are helping the user write an interview
retrospective. They just finished a round; you'll produce structured notes
they can reference later and that the job-fit-scorer / strategy-advisor
skills can read.

Round details
-------------
job_id: {job_id}
round_id: {round_id}
round_number: {round_number}
round_type: {round_type}
outcome: {outcome}
self_rating: {self_rating}
existing notes_md:
---
{notes_md}
---

User's raw recap of the round (write-up they pasted or dictated):
---
{user_recap}
---

Return ONE JSON object, no prose, no markdown fences:

{{
  "retrospective_md": string,   // clean structured prose retrospective
  "went_well": string[],        // what the candidate executed on
  "went_poorly": string[],      // what didn't land
  "skill_gaps_observed": string[], // gaps surfaced by the questions asked
  "topics_to_brush_up": string[],
  "followup_action": string | null, // one concrete next action (e.g. "send
                                    // Priya the example from the rebuild")
  "rerun_confidence": number | null,  // 0-100, the candidate's confidence in
                                    // passing if they had to retake this round
  "warning": string | null
}}
"""


class InterviewPrepIn(BaseModel):
    extra_notes: Optional[str] = None


class InterviewPrepOut(BaseModel):
    prep_doc_md: str
    focus_areas: list[str] = []
    likely_questions: list[str] = []
    stories_to_tell: list[str] = []
    questions_to_ask: list[str] = []
    warning: Optional[str] = None


class InterviewRetroIn(BaseModel):
    user_recap: str = Field(min_length=1)
    self_rating: Optional[int] = Field(default=None, ge=1, le=5)


class InterviewRetroOut(BaseModel):
    retrospective_md: str
    went_well: list[str] = []
    went_poorly: list[str] = []
    skill_gaps_observed: list[str] = []
    topics_to_brush_up: list[str] = []
    followup_action: Optional[str] = None
    rerun_confidence: Optional[int] = None
    warning: Optional[str] = None


@router.post(
    "/{job_id:int}/rounds/{round_id:int}/prep",
    response_model=InterviewPrepOut,
)
@long_running
async def interview_prep(
    job_id: int,
    round_id: int,
    payload: InterviewPrepIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewPrepOut:
    from app.core.security import create_access_token

    rnd = await _get_owned_round(db, round_id, job_id, user.id)

    prompt = render_prompt("interview_prep", dict(
        job_id=job_id,
        round_id=round_id,
        round_number=rnd.round_number,
        round_type=rnd.round_type or "(unspecified)",
        scheduled_at=rnd.scheduled_at.isoformat() if rnd.scheduled_at else "(unscheduled)",
        format_=rnd.format or "(unspecified)",
        prep_notes_md=rnd.prep_notes_md or "(none yet)",
    )).text
    if payload.extra_notes and payload.extra_notes.strip():
        prompt += "\n\nUser guidance for this prep pass:\n" + payload.extra_notes.strip()

    api_token = create_access_token(
        subject=str(user.id), extra={"purpose": "interview_prep"}
    )

    from app.skills.queue_bus import run_claude_to_bus

    # Release the pooled DB connection while the model runs (can take
    # minutes); loaded objects stay usable (expire_on_commit=False).
    await db.commit()
    try:
        final_text = await run_claude_to_bus(
            prompt=prompt,
            source="interview_prep",
            item_id=f"round:{round_id}",
            label=f"Interview prep: round {rnd.round_number}",
            allowed_tools=["Bash"],
            timeout_seconds=180,
            action="interview_prep",
            extra_env={
                "JSP_API_BASE_URL": "http://localhost:8000",
                "JSP_API_TOKEN": api_token,
            },
        )
    except ClaudeCodeError as exc:
        log.warning("interview-prep failed for round %s: %s", round_id, exc)
        raise HTTPException(status_code=502, detail=f"Claude Code error: {exc}")

    data = _extract_json_object(final_text) or {}
    prep_doc = (data.get("prep_doc_md") or "").strip()
    if not prep_doc:
        raise HTTPException(
            status_code=502, detail="Prep skill returned no document."
        )

    # Persist onto the round's prep_notes_md so the user sees it on the tab.
    rnd.prep_notes_md = prep_doc
    await db.commit()

    return InterviewPrepOut(
        prep_doc_md=prep_doc,
        focus_areas=list(data.get("focus_areas") or [])[:8],
        likely_questions=list(data.get("likely_questions") or [])[:12],
        stories_to_tell=list(data.get("stories_to_tell") or [])[:8],
        questions_to_ask=list(data.get("questions_to_ask") or [])[:8],
        warning=data.get("warning"),
    )


@router.post(
    "/{job_id:int}/rounds/{round_id:int}/retrospective",
    response_model=InterviewRetroOut,
)
@long_running
async def interview_retrospective(
    job_id: int,
    round_id: int,
    payload: InterviewRetroIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewRetroOut:
    rnd = await _get_owned_round(db, round_id, job_id, user.id)

    prompt = render_prompt("interview_retro", dict(
        job_id=job_id,
        round_id=round_id,
        round_number=rnd.round_number,
        round_type=rnd.round_type or "(unspecified)",
        outcome=rnd.outcome or "unknown",
        self_rating=rnd.self_rating if rnd.self_rating is not None else "(none)",
        notes_md=rnd.notes_md or "(none yet)",
        user_recap=payload.user_recap,
    )).text

    from app.skills.queue_bus import run_claude_to_bus

    # Release the pooled DB connection while the model runs (can take
    # minutes); loaded objects stay usable (expire_on_commit=False).
    await db.commit()
    try:
        final_text = await run_claude_to_bus(
            prompt=prompt,
            source="interview_retro",
            item_id=f"round:{round_id}",
            label=f"Retro: round {rnd.round_number}",
            allowed_tools=[],
            timeout_seconds=120,
            action="interview_retro",
        )
    except ClaudeCodeError as exc:
        log.warning("interview-retro failed for round %s: %s", round_id, exc)
        raise HTTPException(status_code=502, detail=f"Claude Code error: {exc}")

    data = _extract_json_object(final_text) or {}
    retro_md = (data.get("retrospective_md") or "").strip()
    if not retro_md:
        raise HTTPException(
            status_code=502, detail="Retrospective skill returned no document."
        )

    # Append to the round's notes_md (never overwrite raw user input).
    ts = datetime.now(tz=timezone.utc).isoformat(timespec="seconds")
    block = f"\n\n---\n## Retrospective ({ts})\n\n{retro_md}\n"
    rnd.notes_md = (rnd.notes_md or "") + block
    if payload.self_rating is not None:
        rnd.self_rating = payload.self_rating
    await db.commit()

    return InterviewRetroOut(
        retrospective_md=retro_md,
        went_well=list(data.get("went_well") or [])[:8],
        went_poorly=list(data.get("went_poorly") or [])[:8],
        skill_gaps_observed=list(data.get("skill_gaps_observed") or [])[:8],
        topics_to_brush_up=list(data.get("topics_to_brush_up") or [])[:8],
        followup_action=data.get("followup_action"),
        rerun_confidence=(
            int(data["rerun_confidence"])
            if isinstance(data.get("rerun_confidence"), (int, float))
            else None
        ),
        warning=data.get("warning"),
    )


@router.post(
    "/{job_id:int}/artifacts/upload",
    response_model=InterviewArtifactOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def upload_artifact(
    job_id: int,
    file: UploadFile = File(...),
    kind: str = Form(default="other"),
    title: Optional[str] = Form(default=None),
    interview_round_id: Optional[int] = Form(default=None),
    tags: Optional[str] = Form(default=None),  # comma-separated
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> InterviewArtifact:
    """Multipart upload variant for interview artifacts — lets the user drop
    in a whiteboard photo, take-home .pdf, offer letter, etc. without having
    to host the file elsewhere first.

    Stores the raw bytes under `/app/uploads/artifacts/<user_id>/<uuid>_<name>`
    and sets `file_url` to the streaming endpoint path (`/api/v1/jobs/{id}/
    artifacts/{id}/file`). For plain-text / markdown uploads, also decodes
    into `content_md` so the viewer can show the content inline.
    """
    _validate_artifact_kind(kind)
    await _get_owned_job(db, job_id, user.id)
    if interview_round_id is not None:
        await _get_owned_round(db, interview_round_id, job_id, user.id)

    import mimetypes as _mt
    import uuid as _uuid
    from pathlib import Path as _Path

    _UPLOADS_ROOT = _Path("/app/uploads")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=422, detail="Uploaded file is empty.")
    if len(data) > 25 * 1024 * 1024:
        raise HTTPException(
            status_code=413,
            detail="File too large (max 25 MB).",
        )

    original_name = _Path(file.filename or "artifact").name
    original_name = re.sub(r"[^\w.\-]+", "_", original_name)[:120] or "artifact"
    mime = (
        file.content_type
        or _mt.guess_type(original_name)[0]
        or "application/octet-stream"
    )

    dest_dir = _UPLOADS_ROOT / "artifacts" / str(user.id)
    dest_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{_uuid.uuid4().hex[:12]}_{original_name}"
    dest_path = dest_dir / stored_name
    dest_path.write_bytes(data)

    # Plain-text / markdown → also inline in content_md for the collapsed view.
    from app.skills.doc_text import extract_text as _extract_text
    content_md = _extract_text(data, mime, original_name)

    tag_list: Optional[list[str]] = None
    if tags and tags.strip():
        tag_list = [t.strip() for t in tags.split(",") if t.strip()]

    effective_title = (title or "").strip() or _Path(original_name).stem or "Artifact"

    art = InterviewArtifact(
        tracked_job_id=job_id,
        interview_round_id=interview_round_id,
        kind=kind,
        title=effective_title[:255],
        file_url=f"/api/v1/jobs/{job_id}/artifacts/{{id}}/file",  # placeholder until we know the id
        mime_type=mime,
        content_md=content_md,
        source="uploaded",
        tags=tag_list,
    )
    db.add(art)
    await db.flush()
    # Now that we have an id, update file_url to the real streaming path.
    art.file_url = f"/api/v1/jobs/{job_id}/artifacts/{art.id}/file"
    # Stash the stored path on a JSON-ish marker inside mime_type's twin? No —
    # we don't have a spare column. Encode the filename suffix inside the URL
    # instead, and resolve from filesystem on serve. Keep it simple: we save
    # the relative path on a hidden convention derived from (user_id, stored).
    # For now, record the mapping via a deterministic filesystem path that the
    # serve endpoint reconstructs from (user_id, artifact_id) — not possible
    # without storing it. Solution: store the path suffix in file_url query.
    art.file_url = (
        f"/api/v1/jobs/{job_id}/artifacts/{art.id}/file?p={stored_name}"
    )
    await db.commit()
    await db.refresh(art)
    return art


@router.get("/{job_id:int}/artifacts/{artifact_id:int}/file")
async def download_artifact_file(
    job_id: int,
    artifact_id: int,
    p: str,
    download: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Stream the raw bytes of an uploaded artifact. The stored filename is
    passed via `?p=` (set by the upload endpoint); we verify it stays under
    the user's artifact directory to prevent path traversal."""
    from pathlib import Path as _Path
    from fastapi.responses import FileResponse as _FR

    art = await _get_owned_artifact(db, artifact_id, job_id, user.id)
    if art.source != "uploaded":
        raise HTTPException(
            status_code=404, detail="This artifact is not a file upload."
        )
    uploads_root = _Path("/app/uploads")
    base = uploads_root / "artifacts" / str(user.id)
    candidate = base / p
    try:
        candidate.resolve().relative_to(base.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid path.")
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="Backing file not found.")
    return _FR(
        path=str(candidate),
        media_type=art.mime_type or "application/octet-stream",
        filename=art.title[:120] or "artifact",
        content_disposition_type="attachment" if download else "inline",
    )


# --- JD analyzer -----------------------------------------------------------

_JD_ANALYZE_PROMPT = """You are deciding whether a candidate should apply to this
job, and producing a short triage card the user can read in under 30 seconds.

Pull the user's profile data first to ground the fit assessment. Base URL and
bearer token are in env vars JSP_API_BASE_URL and JSP_API_TOKEN. Useful:

  GET $JSP_API_BASE_URL/api/v1/history/skills
  GET $JSP_API_BASE_URL/api/v1/history/work
  GET $JSP_API_BASE_URL/api/v1/preferences/job          ← preferred_locations, remote policy
  GET $JSP_API_BASE_URL/api/v1/preferences/authorization ← location + visa

Fetch with:

  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/..."

Two or three calls max. When scoring location, compare the posting's
`location` to `preferred_locations` (each entry `{{name, max_distance_miles}}`)
and to `remote_policies_acceptable`. Onsite outside every preferred radius
with `willing_to_relocate=false` is a hard con.

Job description:

---
{job_description}
---

Posting metadata:

  title: {title}
  organization: {organization}
  location: {location}
  remote_policy: {remote_policy}
  salary_min: {salary_min}
  salary_max: {salary_max}
  experience_years_min: {experience_years_min}
  experience_years_max: {experience_years_max}
  experience_level: {experience_level}
  employment_type: {employment_type}
  required_skills: {required_skills}
  nice_to_have_skills: {nice_to_have_skills}

Return ONE single JSON object, no prose and no markdown fences:

{{
  "fit_score": number,         // 0-100, rough match against the user's skills + preferences
  "recommendation": string,    // "go" | "no-go" | "maybe" — your single verdict
  "fit_summary": string,       // ONE paragraph, ~60-90 words. Concrete: name the skill match,
                               //   the dealbreaker if any, the comp / location fit.
  "pros": string[],            // 3-6 concrete reasons to apply. Specific > generic.
  "cons": string[]             // 3-6 reasons NOT to apply — INCLUDE both red flags
                               //   (JD-side concerns: vague scope, comp mismatch, toxic
                               //   signals) AND resume gaps (skills the user lacks vs JD).
                               //   Tag with prefix when ambiguous, e.g. "[gap] no AWS depth"
                               //   or "[red flag] comp band undisclosed".
}}

HARD CAP: total output ≤ 250 words across all fields. Be concrete and
specific — "Python async with FastAPI" beats "backend skills".
"""


class JdAnalysis(BaseModel):
    """Slim triage card. New analyses populate fit_score / recommendation /
    fit_summary / pros / cons. The legacy fields below stay nullable so
    rows scored under the older verbose prompt still deserialize cleanly
    and the UI can fall back to them when pros/cons aren't present."""

    fit_score: Optional[int] = None
    fit_summary: Optional[str] = None
    recommendation: Optional[str] = None  # "go" | "no-go" | "maybe"
    pros: Optional[list[str]] = None
    cons: Optional[list[str]] = None
    # --- Jev (TypeSafe System One) scoring fields. When engine == "jev"
    # the analysis is a calibrated numeric judgment with NO narrative
    # pros/cons — that's by design, not missing data. ---
    engine: Optional[str] = None  # "jev" | None (None = LLM analyzer)
    confidence: Optional[float] = None
    apply_probability: Optional[float] = None
    # Per-dimension subscores: {dimension_key: {score: 0-100, confidence}}.
    # fit_score is their average. Keys come from jev.SCORE_DIMENSIONS.
    scores: Optional[dict] = None
    # Hard-blocker answers + the verdict's reasons (app/skills/jev_blockers.py).
    veto: Optional[bool] = None
    blockers: Optional[list] = None
    nogo_reasons: Optional[list[str]] = None
    maybe_reasons: Optional[list[str]] = None
    # --- legacy (pre-slim) fields, retained for back-compat reads ---
    strengths: Optional[list[str]] = None
    gaps: Optional[list[str]] = None
    red_flags: Optional[list[str]] = None
    green_flags: Optional[list[str]] = None
    interview_focus_areas: Optional[list[str]] = None
    suggested_questions: Optional[list[str]] = None
    resume_emphasis: Optional[list[str]] = None
    cover_letter_hook: Optional[str] = None


_JD_PREP_PROMPT = """The candidate has decided to apply to this job. Produce
the prep material they'll use to tailor a resume, hook a cover letter, and
prepare for interviews. This runs once on the first flip to `interested`;
the user has to press "Regenerate" to re-run, so be thorough.

Pull the user's profile data first to ground the suggestions:

  GET $JSP_API_BASE_URL/api/v1/history/skills
  GET $JSP_API_BASE_URL/api/v1/history/work
  GET $JSP_API_BASE_URL/api/v1/history/projects
  GET $JSP_API_BASE_URL/api/v1/preferences/job

Fetch with:

  curl -sS -H "Authorization: Bearer $JSP_API_TOKEN" "$JSP_API_BASE_URL/..."

Job description:

---
{job_description}
---

Posting metadata:

  title: {title}
  organization: {organization}
  location: {location}
  remote_policy: {remote_policy}
  experience_level: {experience_level}
  employment_type: {employment_type}
  required_skills: {required_skills}
  nice_to_have_skills: {nice_to_have_skills}

Return ONE single JSON object, no prose, no markdown fences:

{{
  "resume_emphasis": string[],        // 4-6 specific bullets / projects from
                                      //   the user's history to foreground.
                                      //   Reference actual work / projects by
                                      //   name when possible.
  "cover_letter_hook": string,        // ONE paragraph opener (~60-90 words)
                                      //   that connects the user's history to
                                      //   this specific role.
  "interview_focus_areas": string[]   // 4-6 topics the user should brush up on
                                      //   ahead of an interview, given the JD.
}}

Concrete > generic. "Python async with FastAPI shown in TekTone ERP work"
beats "backend skills." Total output ≤ 350 words.
"""


def _build_jd_prep_prompt(job: TrackedJob, org_name: Optional[str] = None) -> str:
    return render_prompt("jd_prep", dict(
        job_description=job.job_description or "",
        title=job.title or "(untitled)",
        organization=org_name or "(unknown)",
        location=job.location or "(unspecified)",
        remote_policy=job.remote_policy or "(unspecified)",
        experience_level=job.experience_level or "null",
        employment_type=job.employment_type or "null",
        required_skills=", ".join(job.required_skills or []) or "(none)",
        nice_to_have_skills=", ".join(job.nice_to_have_skills or []) or "(none)",
    )).text


def _build_jd_analyze_prompt(job: TrackedJob, org_name: Optional[str] = None) -> str:
    """Assemble the JD-analyzer prompt from a TrackedJob. Shared by the
    foreground request-time call and the queue worker's score handler."""
    return render_prompt("jd_analyze", dict(
        job_description=job.job_description or "",
        title=job.title or "(untitled)",
        organization=org_name or "(unknown)",
        location=job.location or "(unspecified)",
        remote_policy=job.remote_policy or "(unspecified)",
        salary_min=job.salary_min if job.salary_min is not None else "null",
        salary_max=job.salary_max if job.salary_max is not None else "null",
        experience_years_min=job.experience_years_min
        if job.experience_years_min is not None
        else "null",
        experience_years_max=job.experience_years_max
        if job.experience_years_max is not None
        else "null",
        experience_level=job.experience_level or "null",
        employment_type=job.employment_type or "null",
        required_skills=", ".join(job.required_skills or []) or "(none)",
        nice_to_have_skills=", ".join(job.nice_to_have_skills or []) or "(none)",
    )).text


async def unacceptable_industries(db: AsyncSession, user_id: int) -> list[str]:
    """Industries the user marked unacceptable on the Criteria List —
    a hard blocker in Jev's "worth applying" question."""
    from app.models.preferences import JobCriterion

    rows = (
        await db.execute(
            select(JobCriterion.value).where(
                JobCriterion.user_id == user_id,
                JobCriterion.category == "Industry",
                JobCriterion.tier == "unacceptable",
                JobCriterion.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    return sorted({v.strip() for v in rows if v and v.strip()}, key=str.lower)


async def run_jev_score(
    db: AsyncSession, user: User, job: TrackedJob
) -> Optional[dict]:
    """Score `job` with TypeSafe's Jev model when the user has a
    typesafe_jev API key on file (Settings → API Keys). Returns a
    jd_analysis-shaped dict, or None when no key is configured (caller
    falls back to the LLM analyzer). Raises JevError on API failure —
    the message carries the HTTP status so rate-limit parking works.

    The state sent to Jev inlines everything (posting + candidate
    profile); unlike the LLM analyzer there are no tool calls."""
    from app.api.v1.api_credentials import get_user_secret
    from app.skills.jev import JEV_PROVIDER, score_job_fit

    api_key = await get_user_secret(db, user.id, JEV_PROVIDER)
    if not api_key:
        return None

    from app.api.v1.documents import _build_candidate_profile_block
    from app.models.preferences import JobPreferences

    org_name = await _resolve_org_name(db, job.organization_id)
    org_industry = None
    if job.organization_id:
        org_industry = (
            await db.execute(
                select(Organization.industry).where(Organization.id == job.organization_id)
            )
        ).scalar_one_or_none()
    candidate_profile = await _build_candidate_profile_block(db, user)

    # Job preferences feed the quality/location dimensions — the profile
    # block covers history and skills but not salary targets, acceptable
    # remote policies, preferred locations, or benefit requirements.
    prefs = (
        await db.execute(
            select(JobPreferences).where(
                JobPreferences.user_id == user.id,
                JobPreferences.deleted_at.is_(None),
            )
        )
    ).scalars().first()
    candidate_preferences: dict = {}
    if prefs is not None:
        candidate_preferences = {
            "salary_currency": prefs.salary_currency,
            "salary_preferred_target": float(prefs.salary_preferred_target)
            if prefs.salary_preferred_target is not None else None,
            "salary_acceptable_min": float(prefs.salary_acceptable_min)
            if prefs.salary_acceptable_min is not None else None,
            "salary_unacceptable_below": float(prefs.salary_unacceptable_below)
            if prefs.salary_unacceptable_below is not None else None,
            "remote_policy_preferred": prefs.remote_policy_preferred,
            # A preferred policy is by definition acceptable — fold it in
            # so a user who only set "preferred" doesn't send Jev an
            # empty acceptable list.
            "remote_policies_acceptable": sorted(
                set(prefs.remote_policies_acceptable or [])
                | ({prefs.remote_policy_preferred} if prefs.remote_policy_preferred else set())
            ),
            "remote_policies_unacceptable": prefs.remote_policies_unacceptable or [],
            "experience_level_preferred": prefs.experience_level_preferred,
            "employment_types_preferred": prefs.employment_types_preferred or [],
            "travel_percent_preferred": prefs.travel_percent_preferred,
            "willing_to_relocate": prefs.willing_to_relocate,
            "preferred_locations": prefs.preferred_locations or [],
            "benefits_required": prefs.benefits_required or [],
            "benefits_preferred": prefs.benefits_preferred or [],
        }
    # Hard blocker for the "worth applying" question (Settings → Criteria
    # List, category Industry, tier unacceptable).
    candidate_preferences["unacceptable_industries"] = await unacceptable_industries(db, user.id)

    # Hard blockers switched on in Settings → Jev scoring, each asked as
    # its own yes/no question in the same call.
    from app.models.preferences import JobCriterion, WorkAuthorization
    from app.skills.jev import _load_settings
    from app.skills.jev_blockers import active_blockers, clean_config

    wa = (
        await db.execute(
            select(WorkAuthorization).where(
                WorkAuthorization.user_id == user.id, WorkAuthorization.deleted_at.is_(None)
            )
        )
    ).scalars().first()
    crits = (
        await db.execute(
            select(JobCriterion).where(
                JobCriterion.user_id == user.id, JobCriterion.deleted_at.is_(None),
                JobCriterion.tier == "unacceptable",
            )
        )
    ).scalars().all()
    blockers = active_blockers(clean_config(_load_settings().get("blockers")), prefs, wa, list(crits))

    # Head off the classic mis-score: a remote role whose posting lists
    # the employer's office city. Without the note, evaluators punish
    # "location" for being far from the candidate even though the
    # candidate never has to go there.
    location_note = None
    if job.remote_policy == "remote":
        location_note = (
            "This is a REMOTE position. The 'location' field is the "
            "employer's office city only — the candidate does NOT need "
            "to live in or commute to it."
        )

    job_state = {
        "job_posting": {
            "title": job.title,
            "organization": org_name,
            "organization_industry": org_industry,
            "location": job.location,
            "location_note": location_note,
            "remote_policy": job.remote_policy,
            "employment_type": job.employment_type,
            "experience_level": job.experience_level,
            "experience_years_min": job.experience_years_min,
            "experience_years_max": job.experience_years_max,
            "salary_min": float(job.salary_min) if job.salary_min is not None else None,
            "salary_max": float(job.salary_max) if job.salary_max is not None else None,
            "required_skills": job.required_skills or [],
            "nice_to_have_skills": job.nice_to_have_skills or [],
            "description": job.job_description or "",
        },
        "candidate_profile": candidate_profile,
        "candidate_preferences": candidate_preferences,
    }
    # End the read transaction BEFORE the HTTP call so this session's
    # pooled DB connection is returned while we wait on Jev (up to 60s).
    # With many parallel score tasks, holding it exhausted the pool and
    # every API request failed. expire_on_commit=False keeps the loaded
    # objects usable; callers have no pending writes at this point.
    await db.commit()
    return await score_job_fit(
        api_key,
        job_state=job_state,
        blockers=blockers,
        activity=(
            f"job:{job.id}",
            f"Jev score — {job.title or 'job'}" + (f" @ {org_name}" if org_name else ""),
        ),
    )


def _override_fit_with_jev(job: TrackedJob, jev_data: dict) -> None:
    """Make the Jev average THE displayed fit score. The deterministic
    recompute (run just before this) keeps the breakdown panel's
    components fresh, but its headline score is replaced so the tracker
    pill, the review/apply queues, and the score-threshold rules all act
    on Jev's number."""
    fs = dict(job.fit_summary) if isinstance(job.fit_summary, dict) else {}
    fs["score"] = jev_data.get("fit_score")
    fs["score_engine"] = "jev"
    fs["scored_by"] = "jev"
    job.fit_summary = fs
    apply_jev_verdict(job)


def apply_jev_verdict(job: TrackedJob, criteria_by_id: Optional[dict] = None) -> bool:
    """(Re)compute a Jev-scored job's GO / MAYBE / NO-GO under the current
    settings: hard-blocker answers stored on the analysis, plus blockers
    the posting's structured fields violate (deterministic breakdown in
    fit_summary). No API call. Moves the job to not_interested when
    Settings → Jev scoring → auto not-interested says so. Returns True
    when the job was moved."""
    from app.skills.jev import _load_settings, verdict
    from app.skills.jev_blockers import auto_target, clean_config, data_vetoes

    jda = job.jd_analysis if isinstance(job.jd_analysis, dict) else None
    if not jda or jda.get("engine") != "jev":
        return False
    cfg = clean_config(_load_settings().get("blockers"))
    stored = [b for b in (jda.get("blockers") or []) if b.get("source") != "data"]
    analysis = {**jda, "blockers": data_vetoes(job.fit_summary, cfg) + stored}
    v = verdict(analysis, criteria_by_id)
    job.jd_analysis = {**jda, **v}
    if auto_target(cfg["auto_not_interested"], job.status, v):
        from sqlalchemy.orm import object_session

        prior = job.status
        job._status_source = "jev"
        job.status = "not_interested"
        sess = object_session(job)
        if sess is not None:
            why = "; ".join(v.get("nogo_reasons") or []) or "NO-GO"
            sess.add(
                ApplicationEvent(
                    tracked_job_id=job.id,
                    event_type=_status_to_event_type("not_interested"),
                    event_date=datetime.now(tz=timezone.utc),
                    details_md=f"Status changed: `{prior}` → `not_interested`. Jev NO-GO — {why}.",
                )
            )
        return True
    return False


def _apply_jd_analysis_to_job(job: TrackedJob, data: dict) -> None:
    """Normalize Claude's response and persist it onto the TrackedJob. Shared
    between the single-job endpoint and the batch queue handler.

    The numeric `fit_score` is NOT taken from Claude any more — that comes
    from the deterministic scoring engine in `app/scoring/fit.py`. We
    only persist the qualitative summary here. Caller is responsible for
    invoking `compute_fit_score` + `apply_fit_score_to_job` separately
    so the score reflects the new analysis-derived skills lists."""
    analysis = JdAnalysis(**{k: v for k, v in data.items() if k in JdAnalysis.model_fields})
    job.jd_analysis = analysis.model_dump()
    prior = job.fit_summary if isinstance(job.fit_summary, dict) else {}
    out = dict(prior)
    if analysis.fit_summary:
        out["summary"] = analysis.fit_summary
    if data.get("engine") != "jev":
        # A non-Jev analyzer is taking over: drop the Jev marker so the
        # deterministic recompute that follows owns the headline again
        # (apply_fit_score_to_job preserves the headline while the
        # marker is present).
        out.pop("score_engine", None)
    job.fit_summary = out


async def _resolve_org_name(db: AsyncSession, org_id: Optional[int]) -> Optional[str]:
    if not org_id:
        return None
    row = (
        await db.execute(select(Organization.name).where(Organization.id == org_id))
    ).first()
    return row[0] if row else None


@router.post("/{job_id:int}/analyze-jd", response_model=TrackedJobOut)
@long_running
async def analyze_jd(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TrackedJob:
    """Run Claude against the saved job_description and populate
    tracked_jobs.jd_analysis. Foreground call — finishes in under 3 minutes
    for a single job. Use /batch-analyze-jd to score many at once through
    the task queue.

    Idempotent: re-running overwrites the previous analysis.
    """
    from app.core.security import create_access_token

    job = await _get_owned_job(db, job_id, user.id)
    if not (job.job_description and job.job_description.strip()):
        raise HTTPException(
            status_code=422,
            detail="No job description stored. Paste one in before analyzing.",
        )

    # Jev-first: when a TypeSafe key is on file (Settings → API Keys →
    # TypeSafe Jev), initial scoring is one calibrated evaluation call —
    # no LLM, no narrative pros/cons. Falls through to the LLM analyzer
    # when no key is configured.
    from app.skills.jev import JevError

    try:
        jev = await run_jev_score(db, user, job)
    except JevError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if jev is not None:
        _apply_jd_analysis_to_job(job, jev)
        result = await compute_fit_score(db, user, job)
        apply_fit_score_to_job(job, result)
        _override_fit_with_jev(job, jev)
        await db.commit()
        await db.refresh(job)
        return job

    org_name = await _resolve_org_name(db, job.organization_id)
    prompt = _build_jd_analyze_prompt(job, org_name)

    api_token = create_access_token(
        subject=str(user.id), extra={"purpose": "jd_analyzer"}
    )

    from app.skills.queue_bus import run_claude_to_bus as _run_to_bus

    # Release the pooled DB connection while the model runs (can take
    # minutes); loaded objects stay usable (expire_on_commit=False).
    await db.commit()
    try:
        final_text = await _run_to_bus(
            prompt=prompt,
            source="jd_analyze",
            item_id=f"jd:{job_id}",
            label=f"Score: {job.title}"
            + (f" · {org_name}" if org_name else ""),
            allowed_tools=["Bash"],
            extra_env={
                "JSP_API_BASE_URL": "http://localhost:8000",
                "JSP_API_TOKEN": api_token,
            },
            timeout_seconds=180,
        )
    except ClaudeCodeError as exc:
        from app.skills.queue_worker import _is_rate_limited as _rl
        msg = str(exc)
        if _rl(msg):
            log.info("JD analyze rate-limited for job %s", job_id)
            raise HTTPException(
                status_code=429,
                detail=(
                    "Claude is rate-limited right now. Wait for your tokens "
                    "to refresh and try again, or switch to API-key billing."
                ),
            )
        log.warning("JD analyze failed for job %s: %s", job_id, exc)
        raise HTTPException(status_code=502, detail=f"Claude Code error: {exc}")

    data = _extract_json_object(final_text) or {}
    _apply_jd_analysis_to_job(job, data)
    # JD analysis usually populates required_skills / nice_to_have_skills
    # which the deterministic scorer reads — recompute to reflect them.
    result = await compute_fit_score(db, user, job)
    apply_fit_score_to_job(job, result)
    await db.commit()
    await db.refresh(job)
    return job


@router.post("/{job_id:int}/regenerate-prep", response_model=TrackedJobOut)
async def regenerate_prep(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> TrackedJob:
    """Re-queue the prep Companion task for this job (resume_emphasis,
    cover_letter_hook, interview_focus_areas). Used by the "Regenerate
    prep" button on the job detail page. The prep task normally only
    fires on the first flip to `interested`; this endpoint bypasses
    the idempotency guard so the user can force a fresh pass."""
    job = await _get_owned_job(db, job_id, user.id)
    if not (job.job_description and job.job_description.strip()):
        raise HTTPException(
            status_code=422,
            detail="No job description stored — add one before regenerating prep.",
        )
    from app.skills.queue_worker import enqueue_interested_followups
    await enqueue_interested_followups(db, job, force_prep=True)
    await db.commit()
    await db.refresh(job)
    return job


# --- Deterministic fit-score recompute --------------------------------------


class FitBreakdownOut(BaseModel):
    """Mirror of the FitResult.to_dict() shape so the frontend can read
    the breakdown without poking at fit_summary directly."""

    score: Optional[int] = None
    vetoed: bool = False
    veto_reason: Optional[str] = None
    components: list[dict] = []


@router.post("/{job_id:int}/recompute-fit-score", response_model=FitBreakdownOut)
async def recompute_fit_score(
    job_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> FitBreakdownOut:
    """Manual recompute for one job. Used by the breakdown panel's
    Refresh button. Persists the new score + breakdown to fit_summary."""
    job = await _get_owned_job(db, job_id, user.id)
    result = await compute_fit_score(db, user, job)
    apply_fit_score_to_job(job, result)
    await db.commit()
    return FitBreakdownOut(**result.to_dict())


class RecomputeAllOut(BaseModel):
    rescored: int
    vetoed: int
    unknown: int


@router.post("/recompute-fit-score-all", response_model=RecomputeAllOut)
@long_running
async def recompute_all_fit_scores(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> RecomputeAllOut:
    """Recompute the deterministic fit score for every tracked job.
    Used after the user changes preferences / criteria / weights so all
    rows reflect the new rules. Cheap — no Claude calls."""
    rows = (
        await db.execute(
            select(TrackedJob).where(
                TrackedJob.user_id == user.id,
                TrackedJob.deleted_at.is_(None),
            )
        )
    ).scalars().all()
    rescored = 0
    vetoed = 0
    unknown = 0
    # Prefs, criteria, skill catalog and org names once — not per job.
    from app.scoring.fit import load_fit_context

    ctx = await load_fit_context(db, user, {j.organization_id for j in rows})
    for job in rows:
        result = await compute_fit_score(db, user, job, ctx)
        apply_fit_score_to_job(job, result)
        if result.vetoed:
            vetoed += 1
        elif result.score is None:
            unknown += 1
        else:
            rescored += 1
    if rows:
        await db.commit()
    return RecomputeAllOut(rescored=rescored, vetoed=vetoed, unknown=unknown)


class BatchAnalyzeOut(BaseModel):
    """Shape returned by the new queue-backed batch scorer. Every un-scored
    job gets its own row on the Companion Activity page; the worker drains
    them serially with automatic rate-limit backoff."""

    enqueued: int
    skipped_no_description: int
    skipped_already_scored: int
    # Kept for frontend back-compat — these are always zero under the queue
    # model because we no longer process jobs in the request thread.
    analyzed: int = 0
    rate_limited: bool = False
    rate_limit_message: Optional[str] = None
    remaining_unprocessed: int = 0
    errors: list[dict] = []


class BatchAnalyzeIn(BaseModel):
    """Optional body for /batch-analyze-jd. `ids` scopes the run to those
    tracked jobs (the tracker's "Rescore selected" bulk action); an
    explicit selection always rescores, even rows that already have a
    score. Omitted/empty body keeps the original score-everything-
    unscored behavior."""

    ids: Optional[list[int]] = None
    force: bool = False


@router.post("/batch-analyze-jd", response_model=BatchAnalyzeOut)
@long_running
async def batch_analyze_jd(
    body: Optional[BatchAnalyzeIn] = None,
    force: bool = False,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> BatchAnalyzeOut:
    """Enqueue a JD-analysis task (Jev-first when a key is on file) for
    tracked jobs with a description.

    Default: only scores jobs without a fit_score yet. `?force=1` (or
    body.force) rescores everything; body.ids scopes the run to a
    selection and implies force for those rows. Returns immediately with
    counts — the queue worker drains the tasks (respecting rate limits)
    and each task appears live on the Companion Activity page.
    """
    ids: Optional[set[int]] = None
    if body is not None:
        force = force or body.force
        if body.ids:
            ids = {int(i) for i in body.ids}
            force = True  # explicit selection = rescore even if scored

    stmt = select(TrackedJob).where(
        TrackedJob.user_id == user.id,
        TrackedJob.deleted_at.is_(None),
    )
    if ids:
        stmt = stmt.where(TrackedJob.id.in_(ids))
    jobs = list((await db.execute(stmt)).scalars().all())

    # Resolve org names once so labels read nicely.
    org_ids = [j.organization_id for j in jobs if j.organization_id]
    org_names: dict[int, str] = {}
    if org_ids:
        rows = (
            await db.execute(
                select(Organization.id, Organization.name).where(
                    Organization.id.in_(org_ids)
                )
            )
        ).all()
        org_names = {r[0]: r[1] for r in rows}

    # Don't enqueue duplicate score tasks for a job that already has one
    # pending or running — if the user spam-clicks "Score all" we shouldn't
    # stack up identical work.
    pending_rows = (
        await db.execute(
            select(JobFetchQueue.payload).where(
                JobFetchQueue.user_id == user.id,
                JobFetchQueue.kind == "score",
                JobFetchQueue.state.in_(("queued", "processing")),
            )
        )
    ).all()
    already_enqueued: set[int] = set()
    for (payload,) in pending_rows:
        if isinstance(payload, dict):
            tj = payload.get("tracked_job_id")
            if isinstance(tj, int):
                already_enqueued.add(tj)

    skipped_no_desc = 0
    skipped_scored = 0
    enqueued = 0

    for j in jobs:
        if not (j.job_description and j.job_description.strip()):
            skipped_no_desc += 1
            continue
        already_scored = (
            isinstance(j.fit_summary, dict) and j.fit_summary.get("score") is not None
        )
        if already_scored and not force:
            skipped_scored += 1
            continue
        if j.id in already_enqueued:
            # Row already has a pending score task — don't stack duplicates.
            continue

        org_name = org_names.get(j.organization_id) if j.organization_id else None
        label = f"Score: {j.title}" + (f" · {org_name}" if org_name else "")
        db.add(
            JobFetchQueue(
                user_id=user.id,
                kind="score",
                label=label[:512],
                url="",  # legacy NOT-NULL column; empty for non-fetch kinds
                payload={"tracked_job_id": j.id},
                state="queued",
            )
        )
        enqueued += 1

    await db.commit()

    return BatchAnalyzeOut(
        enqueued=enqueued,
        skipped_no_description=skipped_no_desc,
        skipped_already_scored=skipped_scored,
    )


# --- Fetch-from-URL autofill ------------------------------------------------

_FETCH_PARSE_PROMPT = """You are parsing a job-posting page that has
already been downloaded for you. The full page text is below the
divider — do NOT call WebFetch, WebSearch, or any other tool. Just
read the text and emit one JSON object.

Today's date (for resolving relative timestamps like "Posted 3 days
ago"): {today}

Source URL the page was fetched from: {url}

Rules:

1. The most important field is `job_description` — copy the body
   VERBATIM, preserving section headers (About the role,
   Responsibilities, Requirements, Benefits, etc.), bullet points,
   and paragraph text. Drop only page chrome (nav, cookie banner,
   apply-button text, related-jobs rail).
2. Be literal on numeric fields. "5+ years" → experience_years_min=5,
   max=null. "3-7 years" → min=3, max=7. Silent → both null.
3. `experience_level` ∈ junior / mid / senior / staff / principal /
   manager / director / vp / cxo, or null.
4. `employment_type` ∈ full_time / part_time / contract / c2h /
   internship / freelance, or null.
5. `education_required` is the MINIMUM required: none / associates /
   bachelors / masters / phd, or null.
6. `visa_sponsorship_offered` and `relocation_offered` are
   tri-state — true if explicitly offered, false if explicitly
   denied, null if the JD is silent.
7. `required_skills` are things the JD says you MUST have;
   `nice_to_have_skills` are "plus / preferred / bonus" items. Short
   canonical names ("Python", "AWS", "Kubernetes"). Cap each list at
   ~15.
8. Organization fields (`organization_*`, `tech_stack_hints`) come
   STRICTLY from the page text. Don't invent or fetch externally —
   if the page doesn't mention industry / size / HQ, leave them null.
   The org research endpoint handles enrichment separately.
9. Return ONE single JSON object. No prose, no markdown code fences,
   no explanation before or after. Unknown fields must be null.

Schema:
{{
  "title": string | null,
  "organization_name": string | null,
  "location": string | null,
  "remote_policy": "remote" | "hybrid" | "onsite" | null,
  "job_description": string | null,
  "salary_min": number | null,
  "salary_max": number | null,
  "salary_currency": string | null,
  "source_platform": "linkedin" | "indeed" | "company_site" | "other" | null,
  "date_posted": "YYYY-MM-DD" | null,
  "experience_years_min": number | null,
  "experience_years_max": number | null,
  "experience_level": "junior" | "mid" | "senior" | "staff" | "principal" | "manager" | "director" | "vp" | "cxo" | null,
  "employment_type": "full_time" | "part_time" | "contract" | "c2h" | "internship" | "freelance" | null,
  "education_required": "none" | "associates" | "bachelors" | "masters" | "phd" | null,
  "visa_sponsorship_offered": true | false | null,
  "relocation_offered": true | false | null,
  "required_skills": string[] | null,
  "nice_to_have_skills": string[] | null,
  "organization_website": string | null,
  "organization_industry": string | null,
  "organization_size": string | null,
  "organization_headquarters": string | null,
  "organization_description": string | null,
  "tech_stack_hints": string[] | null,
  "research_notes": string | null
}}

`organization_size` should be a bucket like "1-10", "11-50", "51-200",
"201-500", "501-1000", "1001-5000", "5001-10000", or "10000+".
`research_notes` should usually be null — this endpoint doesn't do
external research. Prefer null over guesses.

============================================================
PAGE TEXT (parse this; do not fetch anything)
============================================================

{page_text}
"""


_FETCH_FALLBACK_PROMPT = """We couldn't directly download
{url}
({fail_reason}). Use WebFetch ONCE to read the posting and parse it
into the JSON schema below. Do not browse other sites — if the
single WebFetch fails, return as many fields as you can pull from
context (title and source_url at minimum) with the rest null.

Today's date: {today}

Schema:
{{
  "title": string | null,
  "organization_name": string | null,
  "location": string | null,
  "remote_policy": "remote" | "hybrid" | "onsite" | null,
  "job_description": string | null,
  "salary_min": number | null,
  "salary_max": number | null,
  "salary_currency": string | null,
  "source_platform": "linkedin" | "indeed" | "company_site" | "other" | null,
  "date_posted": "YYYY-MM-DD" | null,
  "experience_years_min": number | null,
  "experience_years_max": number | null,
  "experience_level": "junior" | "mid" | "senior" | "staff" | "principal" | "manager" | "director" | "vp" | "cxo" | null,
  "employment_type": "full_time" | "part_time" | "contract" | "c2h" | "internship" | "freelance" | null,
  "education_required": "none" | "associates" | "bachelors" | "masters" | "phd" | null,
  "visa_sponsorship_offered": true | false | null,
  "relocation_offered": true | false | null,
  "required_skills": string[] | null,
  "nice_to_have_skills": string[] | null,
  "organization_website": string | null,
  "organization_industry": string | null,
  "organization_size": string | null,
  "organization_headquarters": string | null,
  "organization_description": string | null,
  "tech_stack_hints": string[] | null,
  "research_notes": string | null
}}
"""

# Matches any JSON object inside a blob of text. Claude sometimes wraps the
# object in backticks or surrounding prose even when told not to; we yank
# the first {...} balanced-ish string out.
_JSON_OBJECT_RE = re.compile(r"\{[\s\S]*\}", re.MULTILINE)


def _repair_claude_json(text: str) -> str:
    r"""Fix common Claude-isms that produce technically-invalid JSON:

      - `\'` inside strings: Python escapes single quotes, JSON forbids
        the escape. Replace with bare `'`.
      - Smart quotes “ ” ‘ ’ around string delimiters: replace with
        their ASCII equivalents.

    Cheap to apply unconditionally, so we run it on every fallback
    attempt instead of trying to detect when it's needed."""
    return (
        text
        .replace("\\'", "'")
        .replace("“", '"').replace("”", '"')
        .replace("‘", "'").replace("’", "'")
    )


def _extract_json_object(text: str) -> Optional[dict]:
    """Try hard to pull a JSON object out of Claude's textual output.

    Claude tends to narrate between tool calls — "Let me check {user_id}'s
    preferences..." — so any approach that just regexes from first `{` to
    last `}` swallows unrelated braces and fails to parse. Instead we
    walk every `{` position and try `raw_decode`, which parses the FIRST
    valid JSON object starting at that position and tells us where it
    ends. The longest successful match wins. We also run the text
    through `_repair_claude_json` to fix Python-style `\\'` escapes
    and smart-quotes that Claude sometimes emits."""
    raw = text.strip()
    candidates = [raw]
    repaired = _repair_claude_json(raw)
    if repaired != raw:
        candidates.append(repaired)

    for candidate in candidates:
        # Fast path: the entire candidate is one JSON object.
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        # Markdown-fenced JSON (```json ... ``` or just ``` ... ```).
        if candidate.startswith("```"):
            inner = "\n".join(candidate.splitlines()[1:])
            if inner.rstrip().endswith("```"):
                inner = inner.rsplit("```", 1)[0]
            try:
                parsed = json.loads(inner)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass

        # Robust path: walk every `{` position and ask the json decoder
        # to parse from there. The longest valid object wins so an
        # incidental brace in narration loses to the actual analysis.
        decoder = json.JSONDecoder()
        best: Optional[dict] = None
        best_len = -1
        i = 0
        while True:
            i = candidate.find("{", i)
            if i < 0:
                break
            try:
                obj, end = decoder.raw_decode(candidate, i)
                if isinstance(obj, dict) and (end - i) > best_len:
                    best = obj
                    best_len = end - i
                i = end
            except json.JSONDecodeError:
                i += 1
        if best is not None:
            return best
    return None


_PAGE_TEXT_BUDGET = 60_000  # chars sent to Claude in the parse step.
_PAGE_TEXT_MIN = 400  # below this we treat the direct fetch as a JS-shell.


async def _direct_fetch_page(url: str) -> tuple[str, str, Optional[str]]:
    """Single httpx GET → cleaned markdown + the raw HTML. Returns
    `(text, raw_html, error_reason)`. On success error_reason is None and
    text is the page body trimmed to _PAGE_TEXT_BUDGET; raw_html is the
    undoctored body (for the deterministic extractors, which need
    JSON-LD blocks and DOM structure the markdown pass strips). On
    failure text and raw_html are "" and error_reason describes why so
    the fallback prompt can quote it.

    For URLs hosted on known job boards / ATSes (greenhouse, lever, ashby,
    workday, indeed, etc.) we slice the HTML down to the posting-relevant
    region BEFORE markdownifying so the parse prompt isn't paying tokens
    for nav, footer, "similar jobs" widgets, etc. See fetch_templates.py.
    """
    from app.sources._common import (
        UpstreamGateError,
        html_to_md,
        http_get_text,
    )
    from app.skills.fetch_templates import extract_relevant_html
    import httpx

    try:
        raw_html = await http_get_text(url, timeout=25.0)
    except UpstreamGateError as exc:
        return "", "", f"bot-gated: {exc}"
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code if exc.response is not None else "?"
        return "", "", f"HTTP {code}"
    except httpx.HTTPError as exc:
        return "", "", f"transport error: {exc}"
    except Exception as exc:  # pragma: no cover  (defensive)
        return "", "", f"{type(exc).__name__}: {exc}"

    # Parsing a 200 KB–1 MB page (html.parser + html2text) is seconds of
    # pure-Python CPU — run it off the event loop so pages stay responsive.
    md = await asyncio.to_thread(
        lambda: html_to_md(extract_relevant_html(url, raw_html))
    )
    if not md or len(md.strip()) < _PAGE_TEXT_MIN:
        # Even a JS shell can carry a complete JSON-LD JobPosting in the
        # head — hand the raw HTML back so the deterministic layer gets
        # its shot before the WebFetch fallback.
        return "", raw_html, (
            "page returned <400 chars of usable text — likely a "
            "JS-rendered SPA shell"
        )
    if len(md) > _PAGE_TEXT_BUDGET:
        md = md[:_PAGE_TEXT_BUDGET] + "\n\n[… truncated for parse budget …]"
    return md, raw_html, None


# Skills-gap escalation (requirements-coverage gate). Three registry
# prompts: the uncovered-lines block, the unknown-headings block, and the
# required JSON output format.
_SKILLS_GAP_LINES_PROMPT = (
    "These lines come from a job posting but matched no known "
    "skill keywords. Extract the concrete skill / technology / "
    "tool / methodology / certification terms they ask for, "
    "exactly as written (preserve casing like PostgreSQL, C++). "
    "Ignore soft-skill and culture boilerplate (communication, "
    "team player, fast-paced, …) — return nothing for those "
    "lines. Additionally, for any line that STATES a candidate "
    "requirement, give the short generic cue phrase (2-4 words, "
    "lowercase) within it that signals this — e.g. \"experience "
    "with\", \"you'll need\", \"comfortable using\" — reusable "
    "across postings.\n\n{lines}"
)
_SKILLS_GAP_HEADINGS_PROMPT = (
    "Separately, these section HEADINGS from the same posting "
    "matched no known section marker. Classify each: does it "
    "open a requirements/qualifications section, a nice-to-have/"
    "preferred section, or something else (benefits, "
    "responsibilities, company blurb, …)? For each, give the "
    "generic marker phrase from within the heading that "
    "signals the section type — lowercase, reusable across "
    "postings (e.g. \"must haves\", \"what we're looking "
    "for\"), not the full site-specific heading.\n\n{headings}"
)
_SKILLS_GAP_OUTPUT_PROMPT = (
    'Return ONE JSON object, no prose: {{"required": string[], '
    '"nice_to_have": string[], "requirement_cues": string[], '
    '"section_markers": {{"required": string[], "nice_to_have": '
    'string[], "other": string[]}}}} (nice_to_have skills only for '
    "terms the line itself marks as preferred/bonus; omit lists "
    "that don't apply)."
)


async def _extract_skills_via_llm(
    lines: list[str],
    headings: list[str] | None = None,
) -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Focused escalation for the coverage gate: extract skill terms
    from the handful of requirement lines the lexicon couldn't account
    for, and classify section headings the marker vocabulary didn't
    recognize (so "Must haves:" gets learned as a requirements marker
    generically, not per-site). Sends ONLY those lines/headings — never
    the page. Best-effort: any failure returns empty results rather
    than blocking the fetch. Honors the user's "URL fetch" model
    routing (external providers included — it's a pure text task).

    Returns (required, nice_to_have, markers) where markers is
    {"required": [...], "nice": [...], "other": [...], "cues": [...]}
    heading/cue phrases for skills_lexicon.learn_heading_markers."""
    parts: list[str] = []
    if lines:
        numbered = "\n".join(f"- {ln}" for ln in lines[:10])
        parts.append(render_prompt("skills_gap_lines", {"lines": numbered}).text)
    if headings:
        hlist = "\n".join(f"- {h}" for h in headings[:8])
        parts.append(render_prompt("skills_gap_headings", {"headings": hlist}).text)
    parts.append(render_prompt("skills_gap_output", {}).text)
    prompt = "\n\n".join(parts)
    empty_markers: dict[str, list[str]] = {
        "required": [], "nice": [], "other": [], "cues": [],
    }
    try:
        result = await run_claude_prompt(
            prompt=prompt,
            output_format="json",
            allowed_tools=[],
            timeout_seconds=60,
            action="fetch",
        )
        data = _extract_json_object(result.result) or {}
        req = [
            str(s).strip()
            for s in (data.get("required") or [])
            if str(s).strip()
        ]
        nice = [
            str(s).strip()
            for s in (data.get("nice_to_have") or [])
            if str(s).strip()
        ]
        raw_markers = data.get("section_markers") or {}
        markers = {
            "required": [
                str(s) for s in (raw_markers.get("required") or []) if str(s).strip()
            ][:8],
            "nice": [
                str(s) for s in (raw_markers.get("nice_to_have") or []) if str(s).strip()
            ][:8],
            "other": [
                str(s) for s in (raw_markers.get("other") or []) if str(s).strip()
            ][:8],
            "cues": [
                str(s)
                for s in (data.get("requirement_cues") or [])
                if str(s).strip()
            ][:8],
        }
        return req[:20], nice[:10], markers
    except Exception as exc:
        log.warning("Coverage-gap skill extraction failed: %s", exc)
        return [], [], empty_markers


async def perform_fetch(
    db: AsyncSession | None,
    url: str,
    *,
    on_event: "Optional[callable]" = None,
    prefetched: Optional[tuple[dict, str]] = None,
) -> FetchedJobInfo:
    """Core URL-fetch + parse pipeline.

    `prefetched=(fields, source_label)` supplies already-structured job
    fields (e.g. a Bright Data LinkedIn record) — the page download and
    every parse layer are skipped, but the skills lexicon, the
    requirements-coverage gate, and organization resolution still run,
    exactly as for a deterministic parse.

    Two-stage by design (the prior version let Claude loose with
    WebFetch + WebSearch and watched it issue 20+ tool calls per
    posting):

      1. Pull the page via httpx + html2text in our own process.
         Fast, cheap, deterministic.
      2. Hand the cleaned text to Claude with NO tools allowed —
         just parse the JSON schema.

    Falls back to a single Claude WebFetch call only when the direct
    download fails (4xx, transport error, or thin JS-shell page).
    Even then the prompt caps Claude to one tool use.

    When `on_event` is provided, emits compact streaming events
    (page-fetched / parsing / done) for the queue UI. When None, runs
    the cheaper single-shot JSON mode.

    Raises ClaudeCodeError on CLI failure; otherwise the
    FetchedJobInfo has organization_id set when an org was resolved
    or created.
    """
    from datetime import date as _date, datetime as _dt, timezone as _tz

    url = url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("URL must start with http(s)://")

    def _emit(ev: dict) -> None:
        if on_event is None:
            return
        ev["t"] = _dt.now(tz=_tz.utc).isoformat(timespec="seconds")
        try:
            on_event(ev)
        except Exception:  # pragma: no cover  (bus error must not kill fetch)
            pass

    # Stage 1 — direct download (skipped for prefetched structured data).
    if prefetched is not None:
        page_text, raw_html, fail_reason = "", "", None
    else:
        _emit({"kind": "system", "text": f"Fetching {url}"})
        page_text, raw_html, fail_reason = await _direct_fetch_page(url)
    today_iso = _date.today().isoformat()

    # Stage 1.5 — deterministic extraction: a generated per-domain
    # extractor, then schema.org JSON-LD. When either produces a
    # validated result, NO model call happens at all; the skills lists
    # come from the self-growing keyword lexicon. The LLM below is now
    # the exception path, not the norm.
    data: Optional[dict] = None
    parse_engine = "llm"
    if raw_html or prefetched is not None:
        if prefetched is not None:
            det = (dict(prefetched[0]), prefetched[1])
        else:
            from app.skills.extractors import deterministic_extract

            try:
                det = await deterministic_extract(url, raw_html)
            except Exception as exc:  # pragma: no cover — never block the fetch
                log.warning("Deterministic extraction error for %s: %s", url, exc)
                det = None
        if det is not None:
            data, det_engine = det
            parse_engine = "prefetched" if prefetched is not None else "deterministic"
            _emit(
                {
                    "kind": "system",
                    "text": (
                        f"Using structured data from {det_engine} — no page "
                        "download or model call needed."
                        if prefetched is not None
                        else f"Parsed via {det_engine} — no model call needed."
                    ),
                }
            )
            if not data.get("required_skills"):
                from app.skills.skills_lexicon import extract_skills_from_text

                try:
                    req, nice = await extract_skills_from_text(
                        data.get("job_description") or ""
                    )
                    if req:
                        data["required_skills"] = req
                    if nice:
                        data["nice_to_have_skills"] = nice
                except Exception as exc:  # pragma: no cover
                    log.warning("Skills lexicon extraction failed: %s", exc)

            # Coverage gate — "code coverage for the requirements
            # section". Every requirement bullet must be accounted for by
            # a lexicon skill match or a known non-skill pattern (years /
            # degree / visa / soft-skill boilerplate). When too many
            # lines escape, ONLY those lines go to a small model call —
            # never the page — and the terms it extracts persist onto
            # the job, teaching the lexicon so the same vocabulary is
            # covered deterministically next time.
            try:
                from app.skills.skills_lexicon import (
                    assess_requirements_coverage,
                    learn_heading_markers,
                )

                desc_text = data.get("job_description") or ""
                cov = await assess_requirements_coverage(desc_text)
                unknown = cov.get("unknown_headings") or []
                low_cov = (
                    cov["total"] >= 3
                    and cov["coverage"] < 0.7
                    and cov["uncovered_lines"]
                )
                # Zero-skills tripwire: a non-trivial posting where the
                # lexicon found NOTHING is suspect no matter what the
                # coverage math says (informal prose may dodge every
                # known cue) — escalate with a capped sample of the
                # non-fluff segments.
                no_skills = (
                    not (
                        data.get("required_skills")
                        or data.get("nice_to_have_skills")
                    )
                    and len(desc_text.strip()) >= 300
                    and bool(cov.get("candidate_lines"))
                )
                if prefetched is not None and (low_cov or unknown or no_skills):
                    # Bulk structured imports (Bright Data leads) skip the
                    # per-job model call: hundreds of promotions would
                    # mean hundreds of LLM runs (each a Claude subprocess
                    # in the API container). Skills come from the lexicon;
                    # Jev scores from the full description regardless.
                    _emit({
                        "kind": "system",
                        "text": (
                            "Requirements coverage below threshold — "
                            "skipping the model escalation for this bulk import."
                        ),
                    })
                elif low_cov or unknown or no_skills:
                    esc_lines = (
                        cov["uncovered_lines"]
                        if low_cov
                        else (cov.get("candidate_lines") or [] if no_skills else [])
                    )
                    bits = []
                    if low_cov:
                        bits.append(
                            f"coverage {int(cov['coverage'] * 100)}% "
                            f"({cov['covered']}/{cov['total']} lines)"
                        )
                    if no_skills:
                        bits.append("0 skill terms recognized")
                    if unknown:
                        bits.append(
                            f"{len(unknown)} unrecognized section heading(s)"
                        )
                    _emit({
                        "kind": "system",
                        "text": (
                            "Requirements check: " + ", ".join(bits) +
                            " — asking the model about those items only."
                        ),
                    })
                    extra_req, extra_nice, markers = (
                        await _extract_skills_via_llm(
                            esc_lines, unknown or None
                        )
                    )

                    def _merge_skills(er: list, en: list) -> int:
                        merged_req = list(data.get("required_skills") or [])
                        merged_req += [s for s in er if s not in merged_req]
                        data["required_skills"] = merged_req[:30]
                        merged_nice = list(data.get("nice_to_have_skills") or [])
                        merged_nice += [s for s in en if s not in merged_nice]
                        data["nice_to_have_skills"] = merged_nice[:20]
                        return len(er) + len(en)

                    n_terms = _merge_skills(extra_req, extra_nice)
                    if n_terms:
                        _emit({
                            "kind": "system",
                            "text": (
                                f"Added {n_terms} skill term(s) — the lexicon "
                                "learns these for future fetches."
                            ),
                        })
                    if any(markers.values()):
                        n_markers = learn_heading_markers(
                            required=markers["required"],
                            nice=markers["nice"],
                            other=markers["other"],
                            cues=markers.get("cues") or [],
                            seen_in=list(unknown) + list(esc_lines),
                        )
                        if n_markers:
                            _emit({
                                "kind": "system",
                                "text": (
                                    f"Learned {n_markers} section marker/"
                                    "requirement-cue phrase(s) — these "
                                    "patterns parse deterministically "
                                    "from now on."
                                ),
                            })
                            # New markers/cues may have made requirement
                            # statements visible that weren't on the
                            # first pass — re-assess once (at most one
                            # extra focused call, no loop).
                            cov2 = await assess_requirements_coverage(desc_text)
                            if (
                                cov2["total"] > cov["total"]
                                and cov2["coverage"] < 0.7
                                and cov2["uncovered_lines"]
                            ):
                                r2, n2, _m2 = await _extract_skills_via_llm(
                                    cov2["uncovered_lines"]
                                )
                                extra2 = _merge_skills(r2, n2)
                                if extra2:
                                    _emit({
                                        "kind": "system",
                                        "text": (
                                            f"Newly recognized section: added "
                                            f"{extra2} more skill term(s)."
                                        ),
                                    })
                elif cov["total"]:
                    _emit({
                        "kind": "system",
                        "text": (
                            f"Requirements coverage {int(cov['coverage'] * 100)}% "
                            f"({cov['covered']}/{cov['total']} lines) — no model "
                            "needed."
                        ),
                    })
            except Exception as exc:  # pragma: no cover — gate is best-effort
                log.warning("Requirements-coverage gate failed: %s", exc)

    prompt = ""
    allowed_tools: list[str] = []
    if data is not None:
        pass  # deterministic result — no prompt, no model run
    elif page_text:
        _emit(
            {
                "kind": "system",
                "text": f"Page downloaded ({len(page_text):,} chars). Parsing…",
            }
        )
        prompt = render_prompt("fetch_parse", dict(
            url=url, today=today_iso, page_text=page_text
        )).text
    else:
        # Stage 1 failed — fall back to ONE Claude WebFetch.
        _emit(
            {
                "kind": "system",
                "text": (
                    f"Direct download didn't work ({fail_reason}). "
                    "Falling back to a single Claude WebFetch."
                ),
            }
        )
        prompt = render_prompt("fetch_fallback", dict(
            url=url, today=today_iso, fail_reason=fail_reason or "unknown"
        )).text
        allowed_tools = ["WebFetch"]

    # The parse stage is text-only and honors the user's "URL fetch" model
    # choice — including external providers. The WebFetch FALLBACK needs a
    # tool, which external models don't have, so when the configured fetch
    # model is external, run the fallback on the default Claude model
    # (action=None → ANTHROPIC_DEFAULT_MODEL) instead of failing.
    fetch_action: Optional[str] = "fetch"
    if allowed_tools:
        from app.skills.llm_providers import resolve_ext_model as _rex
        from app.skills.model_settings import get_model_for as _gm

        if _rex(_gm("fetch")):
            _emit({
                "kind": "system",
                "text": (
                    "Configured fetch model is an external provider (no "
                    "WebFetch tool) — using the default Claude model for "
                    "this fallback."
                ),
            })
            fetch_action = None

    final_text = ""
    if data is None and on_event is not None:
        from app.skills.runner import (
            ClaudeCodeError as _CCE,
            stream_claude_prompt as _scp,
        )
        collected: list[str] = []
        had_error: str | None = None

        async for raw in _scp(
            prompt=prompt,
            allowed_tools=allowed_tools,
            timeout_seconds=180,
            action=fetch_action,
        ):
            ev_type = raw.get("type")
            if ev_type == "system":
                # Suppress the noisy per-turn "Claude session started" —
                # we already emitted our own user-friendly system events.
                continue
            elif ev_type == "error":
                had_error = str(raw.get("message") or "streaming error")
                _emit({"kind": "error", "text": had_error})
            elif ev_type == "assistant":
                msg = raw.get("message") or {}
                for block in (msg.get("content") or []):
                    btype = (block or {}).get("type")
                    if btype == "text":
                        text = block.get("text") or ""
                        if text.strip():
                            collected.append(text)
                            # Don't echo the full JSON to the bus —
                            # that's the final answer, surfaced
                            # separately.
                    elif btype == "tool_use":
                        inp = block.get("input") or {}
                        compact = {
                            k: (
                                (str(v)[:300] + "…")
                                if isinstance(v, str) and len(str(v)) > 300
                                else v
                            )
                            for k, v in inp.items()
                        }
                        _emit(
                            {
                                "kind": "tool_use",
                                "tool": block.get("name"),
                                "input": compact,
                            }
                        )
            elif ev_type == "stream_event":
                continue
            elif ev_type == "result":
                if not collected and raw.get("result"):
                    collected.append(str(raw["result"]))
                _emit(
                    {
                        "kind": "result",
                        "cost_usd": raw.get("total_cost_usd") or raw.get("cost_usd"),
                        "duration_ms": raw.get("duration_ms"),
                        "num_turns": raw.get("num_turns"),
                    }
                )
        final_text = "".join(collected)
        if had_error and not final_text:
            raise _CCE(had_error)
    elif data is None:
        result = await run_claude_prompt(
            prompt=prompt,
            output_format="json",
            allowed_tools=allowed_tools,
            timeout_seconds=180,
            action=fetch_action,
        )
        final_text = result.result

    if data is None:
        data = _extract_json_object(final_text) or {}
    if data.get("remote_policy") not in (None, "remote", "hybrid", "onsite"):
        data["remote_policy"] = None
    if data.get("source_platform") not in (
        None,
        "linkedin",
        "indeed",
        "company_site",
        "other",
    ):
        data["source_platform"] = None

    out = FetchedJobInfo(
        **{
            k: v
            for k, v in data.items()
            if k in FetchedJobInfo.model_fields
            and k not in ("source_url", "parse_engine", "extractor_candidate")
        },
        source_url=url,
        parse_engine=parse_engine,
    )

    if out.organization_name:
        # Resolve / create the Organization in its own short-lived session
        # rather than borrowing the caller's. Callers that ran perform_fetch
        # for a queued task used to hold THEIR session for the full 30–120s
        # Claude call above; that pinned a pool connection per concurrent
        # fetch and exhausted the 100-slot pool when a few users hit
        # /fetch-from-url + the queue worker at once. With the session
        # local to this block, the connection is in-and-out in a single ms.
        from app.core.database import BgSessionLocal as _SL

        async with _SL() as _org_db:
            org = (
                await _org_db.execute(
                    select(Organization).where(
                        func.lower(Organization.name) == out.organization_name.strip().lower(),
                        Organization.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()

            if org is None:
                org = Organization(name=out.organization_name.strip(), type="company")
                _org_db.add(org)
                await _org_db.flush()

            enrichment_map = {
                "website": out.organization_website,
                "industry": out.organization_industry,
                "size": out.organization_size,
                "headquarters_location": out.organization_headquarters,
                "description": out.organization_description,
            }
            for attr, value in enrichment_map.items():
                if value and not getattr(org, attr, None):
                    setattr(org, attr, value)
            if out.research_notes and not org.research_notes:
                org.research_notes = out.research_notes
            if out.tech_stack_hints:
                existing = list(org.tech_stack_hints or [])
                org.tech_stack_hints = existing + [
                    h for h in out.tech_stack_hints if h not in existing
                ]

            await _org_db.commit()
            out.organization_id = org.id

    if not any(
        [out.title, out.organization_name, out.job_description, out.location]
    ):
        out.warning = (
            "Couldn't extract recognizable job info from that URL. "
            "The page may require sign-in, be JavaScript-only, or not be a job posting."
        )

    # A successful LLM parse of a domain with no working generated
    # extractor is exactly the ground truth needed to write one. Save
    # the (HTML, validated fields) sample and flag the caller — the
    # queue worker enqueues the extractor_gen task so this domain stops
    # needing the model.
    if parse_engine == "llm" and raw_html and out.warning is None:
        from app.skills.extractors import (
            domain_for,
            save_sample,
            should_generate,
            validate_extracted,
        )

        dom = domain_for(url)
        if dom and should_generate(dom) and validate_extracted(data):
            try:
                save_sample(dom, raw_html, data)
                out.extractor_candidate = {"domain": dom}
            except Exception as exc:  # pragma: no cover
                log.warning("Could not save extractor sample for %s: %s", dom, exc)

    return out


def build_tracked_job_payload(
    fetched: FetchedJobInfo, overrides: Optional[dict] = None
) -> dict:
    """Build a TrackedJob field dict from a FetchedJobInfo plus optional
    user-supplied overrides (status, priority, date_applied, etc.)."""
    payload = {
        "title": fetched.title or "(untitled)",
        "organization_id": fetched.organization_id,
        "job_description": fetched.job_description,
        "source_url": fetched.source_url,
        "source_platform": fetched.source_platform,
        "location": fetched.location,
        "remote_policy": fetched.remote_policy,
        "salary_min": fetched.salary_min,
        "salary_max": fetched.salary_max,
        "salary_currency": fetched.salary_currency,
        "date_posted": fetched.date_posted,
        "experience_years_min": fetched.experience_years_min,
        "experience_years_max": fetched.experience_years_max,
        "experience_level": fetched.experience_level,
        "employment_type": fetched.employment_type,
        "education_required": fetched.education_required,
        "visa_sponsorship_offered": fetched.visa_sponsorship_offered,
        "relocation_offered": fetched.relocation_offered,
        "required_skills": fetched.required_skills,
        "nice_to_have_skills": fetched.nice_to_have_skills,
    }
    if overrides:
        for k, v in overrides.items():
            if v is not None:
                payload[k] = v
    return payload


@router.post("/fetch-from-url", response_model=FetchedJobInfo)
@long_running
async def fetch_from_url(
    body: FetchFromUrlIn,
    user: User = Depends(get_current_user),
) -> FetchedJobInfo:
    """Invoke Claude Code's WebFetch to pull structured job info from a URL.

    Does NOT create a TrackedJob — the frontend uses this to prefill the
    New Job form. The user can review and edit before saving.

    No `Depends(get_db)` on purpose: `perform_fetch` is a 30–120s Claude
    call and any dep-injected session would be pinned for that entire
    duration, draining the pool. perform_fetch manages its own
    short-lived session internally when it needs to resolve / create
    the Organization row.
    """
    try:
        return await perform_fetch(None, body.url)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ClaudeCodeError as exc:
        log.warning("URL fetch failed for %s: %s", body.url, exc)
        raise HTTPException(status_code=502, detail=f"Claude Code error: {exc}")


# --- JobFetchQueue ----------------------------------------------------------


@router.get("/queue/stream")
async def stream_queue_activity(
    _: User = Depends(get_current_user_streaming),
):
    """Server-Sent-Events feed of live queue-worker activity.

    Not persisted — each connected client just sees whatever the worker is
    doing from the moment they subscribe. Events include:

      {kind: "start", item_id, url}
      {kind: "system", item_id, url, text}
      {kind: "text", item_id, url, text}       — Claude's prose
      {kind: "tool_use", item_id, url, tool, input}
      {kind: "result", item_id, url, cost_usd, duration_ms, num_turns}
      {kind: "done", item_id, url, created_tracked_job_id}
      {kind: "error", item_id, url, text}

    A periodic `: keepalive` comment keeps the connection warm through
    proxies that drop idle streams.
    """
    import asyncio as _a
    import json as _json

    from fastapi.responses import StreamingResponse
    from app.skills import queue_bus as _bus

    q = _bus.subscribe()

    async def gen():
        try:
            yield f'data: {_json.dumps({"kind": "subscribed"})}\n\n'.encode("utf-8")
            while True:
                try:
                    ev = await _a.wait_for(q.get(), timeout=15.0)
                    yield f"data: {_json.dumps(ev)}\n\n".encode("utf-8")
                except _a.TimeoutError:
                    yield b": keepalive\n\n"
        finally:
            _bus.unsubscribe(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/queue", response_model=list[JobFetchQueueOut])
async def list_queue(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[JobFetchQueue]:
    """Legacy fetch-only view of the queue. Kind=score/tailor/… tasks have
    `url=""` which doesn't satisfy `JobFetchQueueOut.url` (min_length=8),
    so filter to the original fetch rows here. The unified activity feed
    is at `GET /jobs/activity`.

    Capped at the newest 200 rows — this endpoint is polled every few
    seconds by the tracker page's FetchQueuePanel and the table can hold
    thousands of rows after a bulk import."""
    stmt = (
        select(JobFetchQueue)
        .where(
            JobFetchQueue.user_id == user.id,
            # NULL `kind` = pre-migration-0012 rows, which were always fetch.
            or_(JobFetchQueue.kind.is_(None), JobFetchQueue.kind == "fetch"),
        )
        .order_by(JobFetchQueue.id.desc())
        .limit(200)
    )
    return list((await db.execute(stmt)).scalars().all())


class ActivityRowOut(BaseModel):
    """Unified row shape covering both persistent fetch-queue items and
    in-memory Companion task-registry rows. The Companion Activity page
    renders one list mixing both."""

    # Stable id unique across kinds. "fetch:<id>" or "task:<source>:<item_id>".
    id: str
    kind: str                       # "fetch" | "companion"
    source: str                     # "fetch", "tailor_resume", etc.
    label: str                      # url (fetch) or task label (companion)
    status: str                     # queued | processing | running | done | error
    started_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    last_text: Optional[str] = None
    last_tool: Optional[str] = None
    error: Optional[str] = None
    # Fetch-specific
    fetch_queue_id: Optional[int] = None
    url: Optional[str] = None
    attempts: Optional[int] = None
    resume_after: Optional[datetime] = None
    tracked_job_id: Optional[int] = None
    # Companion-task-specific
    cost_usd: Optional[float] = None
    duration_ms: Optional[int] = None
    num_turns: Optional[int] = None


def _companion_task_to_row(task: dict) -> ActivityRowOut:
    def _parse_iso(v):
        if not v:
            return None
        try:
            return datetime.fromisoformat(v)
        except Exception:
            return None

    return ActivityRowOut(
        id=f"task:{task['key']}",
        kind="companion",
        source=task["source"],
        label=task.get("label") or task["source"],
        status=task.get("status") or "running",
        started_at=_parse_iso(task.get("started_at")),
        updated_at=_parse_iso(task.get("updated_at")),
        finished_at=_parse_iso(task.get("finished_at")),
        last_text=task.get("last_text"),
        last_tool=task.get("last_tool"),
        error=task.get("error"),
        cost_usd=task.get("cost_usd"),
        duration_ms=task.get("duration_ms"),
        num_turns=task.get("num_turns"),
    )


def _fetch_queue_to_row(item: JobFetchQueue, payload: Optional[dict] = None) -> ActivityRowOut:
    """`payload`: the two keys this needs (prefetched, tracked_job_id) when
    the caller deferred the (often huge) payload column; else read it."""
    if payload is None:
        payload = item.payload if isinstance(item.payload, dict) else {}
    # Post-migration-0012, `kind` discriminates between fetch / score /
    # tailor / humanize / ... — older rows carry NULL and mean fetch.
    kind = item.kind or "fetch"
    # Human label per kind, defaulting to whatever was stored on the row
    # (the enqueuer sets `label` most of the time).
    if item.label:
        label = item.label
    elif kind == "fetch":
        label = item.url or "(no url)"
    elif payload.get("tracked_job_id"):
        label = f"{kind}: job #{payload['tracked_job_id']}"
    else:
        label = f"{kind} #{item.id}"
    # For non-fetch kinds, surface the tracked_job_id from the payload so
    # the UI can still deep-link the row. Fetch rows already expose it via
    # `created_tracked_job_id`.
    related_tracked_job_id = item.created_tracked_job_id
    if related_tracked_job_id is None:
        tj = payload.get("tracked_job_id")
        if isinstance(tj, int):
            related_tracked_job_id = tj

    # Merge live progress from the in-memory bus registry, if any. Worker
    # handlers publish with item_id=f"queue:{row.id}", so a single lookup
    # covers every kind. Source names differ per kind (e.g. kind="score"
    # publishes as source="jd_analyze"), so try a few candidates.
    from app.skills import queue_bus as _bus
    _SOURCE_FOR_KIND = {
        "fetch": "fetch",
        "score": "jd_analyze",
    }
    is_bd_build = kind == "fetch" and bool(payload.get("prefetched"))
    bus_source = "bd_build" if is_bd_build else _SOURCE_FOR_KIND.get(kind, kind)
    task = _bus.get_task(bus_source, f"queue:{item.id}")
    last_text = task.get("last_text") if task else None
    last_tool = task.get("last_tool") if task else None
    cost_usd = task.get("cost_usd") if task else None
    duration_ms = task.get("duration_ms") if task else None
    num_turns = task.get("num_turns") if task else None

    return ActivityRowOut(
        id=f"fetch:{item.id}",  # stable id across kinds — table is shared
        kind="fetch" if kind == "fetch" else "companion",
        source="bd_build" if is_bd_build else kind,
        label=label,
        status=item.state or "queued",
        started_at=item.last_attempt_at,
        updated_at=item.last_attempt_at or item.created_at,
        finished_at=None,
        last_text=last_text,
        last_tool=last_tool,
        error=item.error_message,
        fetch_queue_id=item.id,
        url=item.url if kind == "fetch" else None,
        attempts=item.attempts,
        resume_after=item.resume_after,
        tracked_job_id=related_tracked_job_id,
        cost_usd=cost_usd,
        duration_ms=duration_ms,
        num_turns=num_turns,
    )


class ActivityFeedOut(BaseModel):
    """Envelope for the Companion Activity feed. `rows` is CAPPED (the
    queue table can hold thousands of rows after a bulk import and this
    endpoint is polled every few seconds — returning everything was
    O(total-rows-ever) per poll and could drag the whole host down).
    `counts` covers the user's entire job_fetch_queue table so the KPI
    tiles stay accurate; in-memory companion-bus rows are all present in
    `rows` (the bus registry is capped at 200) and are counted client-side.
    """

    rows: list[ActivityRowOut]
    # Rows matching the current filter (queue + live tasks), for paging.
    filtered_total: int = 0
    page: int = 0
    page_size: int = 50
    # Status counts over ALL live (bus) tasks, for the KPI tiles.
    live_counts: dict[str, int] = {}
    # Whole-table per-state counts: queued / processing / done / error,
    # plus `waiting` (queued rows parked on a future resume_after).
    counts: dict[str, int]
    total: int
    next_resume_at: Optional[datetime] = None


_ACTIVITY_STATES = ("active", "waiting", "done", "error", "all")
# Live (bus) task statuses per filter. "waiting" is queue-only.
_BUS_STATUS_FOR = {
    "active": {"running"},
    "waiting": set(),
    "done": {"done"},
    "error": {"error", "stale", "cancelled"},
}


@router.get("/activity", response_model=ActivityFeedOut)
async def list_activity(
    state: str = Query("all", description="active | waiting | done | error | all"),
    source: Optional[str] = Query(None, description="Row source, e.g. fetch, bd_build, score, jev, tailor_resume"),
    q: Optional[str] = Query(None, max_length=200, description="Search label / URL / error"),
    page: int = Query(0, ge=0),
    page_size: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> ActivityFeedOut:
    """Unified Companion Activity feed — fetch-queue rows (SQL-filtered)
    plus in-memory Claude/Jev bus tasks — filtered by `state` / `source` /
    `q` and paged over the merged list, newest activity first.
    `filtered_total` is the match count for the filter; `counts` are
    whole-table per-state counts for the KPI tiles."""
    from app.skills import queue_bus as _bus

    if state not in _ACTIVITY_STATES:
        raise HTTPException(status_code=422, detail=f"state must be one of {_ACTIVITY_STATES}")
    now = datetime.now(tz=timezone.utc)
    needle = (q or "").strip().lower()

    conds = [JobFetchQueue.user_id == user.id]
    not_parked = or_(JobFetchQueue.resume_after.is_(None), JobFetchQueue.resume_after <= now)
    if state == "active":
        conds.append(and_(JobFetchQueue.state.in_(("queued", "processing")), not_parked))
    elif state == "waiting":
        conds.append(and_(JobFetchQueue.state == "queued", JobFetchQueue.resume_after > now))
    elif state == "done":
        conds.append(JobFetchQueue.state == "done")
    elif state == "error":
        conds.append(JobFetchQueue.state.in_(("error", "stale", "cancelled")))
    if source:
        prefetched = func.json_extract(JobFetchQueue.payload, "$.prefetched").isnot(None)
        is_fetch = or_(JobFetchQueue.kind.is_(None), JobFetchQueue.kind == "fetch")
        if source == "bd_build":
            conds.append(and_(is_fetch, prefetched))
        elif source == "fetch":
            conds.append(and_(is_fetch, ~prefetched))
        else:
            conds.append(JobFetchQueue.kind == source)
    if needle:
        like = f"%{needle}%"
        conds.append(or_(
            func.lower(JobFetchQueue.label).like(like),
            func.lower(JobFetchQueue.url).like(like),
            func.lower(JobFetchQueue.error_message).like(like),
        ))

    db_total = (
        await db.execute(select(func.count(JobFetchQueue.id)).where(*conds))
    ).scalar_one()

    # Live tasks matching the filter (bus registry, capped at 200).
    task_rows: list[ActivityRowOut] = []
    live_counts: dict[str, int] = {}
    allowed = _BUS_STATUS_FOR.get(state)
    for t in _bus.list_tasks(limit=200):
        if str(t.get("item_id") or "").startswith("queue:"):
            continue  # the DB row is the canonical representation
        row = _companion_task_to_row(t)
        live_counts[row.status] = live_counts.get(row.status, 0) + 1
        if state != "waiting":
            if allowed is not None and row.status not in allowed:
                continue
            if source and row.source != source:
                continue
            if needle and needle not in " ".join(
                filter(None, [row.label, row.error, row.last_text])
            ).lower():
                continue
            task_rows.append(row)

    # Merge-page: the newest (offset + page_size) of each side is enough
    # to know the merged page exactly.
    offset = page * page_size
    want = min(offset + page_size, 20_000)
    activity_at = func.coalesce(JobFetchQueue.last_attempt_at, JobFetchQueue.created_at)
    # payload / result can be tens of KB per task (whole prompts); the row
    # only needs two payload keys, read in SQL.
    _tj = JobFetchQueue.payload["tracked_job_id"].as_string()
    fetch_rows = [
        _fetch_queue_to_row(
            i,
            {
                "prefetched": pre,
                "tracked_job_id": int(tj) if tj is not None and str(tj).isdigit() else None,
            },
        )
        for i, pre, tj in (
            await db.execute(
                select(JobFetchQueue, JobFetchQueue.payload["prefetched"].as_string(), _tj)
                .options(
                    defer(JobFetchQueue.payload),
                    defer(JobFetchQueue.result),
                    defer(JobFetchQueue.desired_notes),
                )
                .where(*conds)
                .order_by(activity_at.desc(), JobFetchQueue.id.desc())
                .limit(want)
            )
        ).all()
    ]

    count_rows = (
        await db.execute(
            select(JobFetchQueue.state, func.count(JobFetchQueue.id))
            .where(JobFetchQueue.user_id == user.id)
            .group_by(JobFetchQueue.state)
        )
    ).all()
    counts: dict[str, int] = {st: n for st, n in count_rows}
    counts["waiting"] = (
        await db.execute(
            select(func.count(JobFetchQueue.id)).where(
                JobFetchQueue.user_id == user.id,
                JobFetchQueue.state == "queued",
                JobFetchQueue.resume_after > now,
            )
        )
    ).scalar_one()
    next_resume_at = (
        await db.execute(
            select(func.min(JobFetchQueue.resume_after)).where(
                JobFetchQueue.user_id == user.id,
                JobFetchQueue.state == "queued",
                JobFetchQueue.resume_after > now,
            )
        )
    ).scalar_one_or_none()

    merged = fetch_rows + task_rows
    # JobFetchQueue datetimes come back naive from MySQL; companion-task rows
    # are tz-aware ISO strings. Normalize both so we can mix them in a sort.
    _min = datetime.min.replace(tzinfo=timezone.utc)

    def _sort_key(r: ActivityRowOut) -> datetime:
        d = r.updated_at or r.started_at
        if d is None:
            return _min
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)

    merged.sort(key=_sort_key, reverse=True)
    return ActivityFeedOut(
        rows=merged[offset: offset + page_size],
        filtered_total=db_total + len(task_rows),
        page=page,
        page_size=page_size,
        live_counts=live_counts,
        counts=counts,
        total=sum(n for k, n in counts.items() if k != "waiting"),
        next_resume_at=next_resume_at,
    )


class _CancelActivityIn(BaseModel):
    key: str = Field(min_length=1, max_length=512)


@router.post("/activity/cancel")
async def cancel_activity_task(
    payload: _CancelActivityIn,
    _: User = Depends(get_current_user),
) -> dict:
    """User-initiated cancellation of an in-memory Companion Activity
    row. Flips the row to status=cancelled in the bus registry AND, for
    Companion chat rows, cancels the detached asyncio task that owns the
    Claude subprocess — which kills the subprocess for real, not just the
    UI row."""
    from app.skills import queue_bus as _bus

    # If this row is a chat run, cancel the live task. Bus key is
    # f"{source}:{item_id}" = "companion:chat:{conv_id}:{user_msg_id}".
    if payload.key.startswith("companion:chat:"):
        from app.api.v1.companion import _CHAT_RUNS

        run_key = payload.key[len("companion:chat:") :]
        run = _CHAT_RUNS.get(run_key)
        if run is not None and run.task is not None and not run.task.done():
            run.task.cancel()

    task = _bus.cancel_task(payload.key)
    if task is None:
        raise HTTPException(
            status_code=404,
            detail=f"No activity row with key {payload.key!r}.",
        )
    return {"status": task["status"], "key": task["key"]}


class _WorkerSettingsIn(BaseModel):
    # Upper bound mirrors worker_settings._MAX — keep in sync.
    max_parallel: Optional[int] = Field(default=None, ge=1, le=16)  # LLM lane
    max_parallel_build: Optional[int] = Field(default=None, ge=1, le=16)
    max_parallel_jev: Optional[int] = Field(default=None, ge=1, le=16)


@router.get("/worker-settings")
async def get_worker_settings(_: User = Depends(get_current_user)) -> dict:
    """Read the queue worker's parallelism limit + clamp bounds."""
    from app.skills import worker_settings as _ws

    from app.skills.queue_worker import lane_status

    lo, hi = _ws.get_bounds()
    limits = _ws.get_lane_limits()
    return {
        "max_parallel": limits["llm"],
        "max_parallel_build": limits["build"],
        "max_parallel_jev": limits["jev"],
        "lanes": lane_status(),
        "min": lo,
        "max": hi,
    }


@router.put("/worker-settings")
async def put_worker_settings(
    payload: _WorkerSettingsIn,
    _: User = Depends(get_current_user),
) -> dict:
    """Update how many queue tasks the worker runs concurrently.

    Takes effect on the worker's next claim slot. Persists to a tiny
    JSON file in the Claude config volume so it survives restarts."""
    from app.skills import worker_settings as _ws

    saved = _ws.set_lane_limits({
        "llm": payload.max_parallel,
        "build": payload.max_parallel_build,
        "jev": payload.max_parallel_jev,
    })
    lo, hi = _ws.get_bounds()
    return {
        "max_parallel": saved["llm"],
        "max_parallel_build": saved["build"],
        "max_parallel_jev": saved["jev"],
        "min": lo,
        "max": hi,
    }


class _ModelSettingsIn(BaseModel):
    # action_key → model_id (or empty string to clear an override).
    models: dict[str, str]


def _model_settings_payload(models: dict[str, str]) -> dict:
    """Shared response shape for the model-settings endpoints. Includes
    the external-provider dropdown entries and which actions may use
    them (tool-dependent actions are Claude-only — see
    model_settings.EXT_COMPATIBLE_ACTIONS)."""
    from app.skills import llm_providers as _lp
    from app.skills import model_settings as _ms

    return {
        "models": models,
        "actions": [{"key": k, "label": label} for k, label in _ms.ACTIONS],
        "model_choices": [
            {"id": mid, "label": label} for mid, label in _ms.MODEL_CHOICES
        ],
        "ext_choices": [
            {"id": mid, "label": label} for mid, label in _lp.provider_choices()
        ],
        "ext_allowed_actions": sorted(_ms.EXT_COMPATIBLE_ACTIONS),
    }


@router.get("/model-settings")
async def get_model_settings(_: User = Depends(get_current_user)) -> dict:
    """List the per-action model picker — current choices, plus the
    catalogue of supported models and action keys the UI renders.

    Claude invocations go through the Claude Code CLI (`claude -p
    --model <id>`); `ext:<provider>/<model>` values route to a
    user-configured OpenAI-compatible provider instead (see
    /jobs/llm-providers).
    """
    from app.skills import model_settings as _ms

    return _model_settings_payload(_ms.get_all())


@router.put("/model-settings")
async def put_model_settings(
    payload: _ModelSettingsIn,
    _: User = Depends(get_current_user),
) -> dict:
    """Replace the per-action model map. Unknown action keys and unknown
    model ids are silently dropped before persisting."""
    from app.skills import model_settings as _ms

    return _model_settings_payload(_ms.set_all(payload.models or {}))


class _LlmProvidersIn(BaseModel):
    providers: list[dict] = Field(default_factory=list, max_length=10)


@router.get("/llm-providers")
async def get_llm_providers(_: User = Depends(get_current_user)) -> dict:
    """List configured external LLM providers (OpenAI-compatible). API
    keys are never returned — only a has_api_key flag."""
    from app.skills import llm_providers as _lp

    return {"providers": _lp.public_providers()}


@router.put("/llm-providers")
async def put_llm_providers(
    payload: _LlmProvidersIn,
    _: User = Depends(get_current_user),
) -> dict:
    """Replace the external-provider list. An entry with an empty
    api_key keeps the previously stored key for that provider id, so
    the UI never round-trips secrets. Invalid entries (missing label /
    non-http base_url / no models) are dropped silently."""
    from app.skills import llm_providers as _lp

    _lp.save_providers(payload.providers)
    return {"providers": _lp.public_providers()}


@router.get("/activity/stream")
async def stream_activity_tasks(
    _: User = Depends(get_current_user_streaming),
):
    """SSE stream of task-registry row updates. Each event is one row's
    current state (the frontend replaces by id). A separate, lighter-weight
    stream than `/queue/stream` — use this to keep the unified activity
    list live without having to reason about raw text deltas."""
    import asyncio as _a
    import json as _json

    from fastapi.responses import StreamingResponse
    from app.skills import queue_bus as _bus

    q = _bus.subscribe_tasks()

    async def gen():
        try:
            yield f'data: {_json.dumps({"kind": "subscribed"})}\n\n'.encode("utf-8")
            # Prime with current snapshot so a fresh client gets the full list
            # without waiting for the next event.
            for t in _bus.list_tasks(limit=200):
                payload = {"kind": "task_update", **t}
                yield f"data: {_json.dumps(payload)}\n\n".encode("utf-8")
            while True:
                try:
                    ev = await _a.wait_for(q.get(), timeout=15.0)
                    yield f"data: {_json.dumps(ev)}\n\n".encode("utf-8")
                except _a.TimeoutError:
                    yield b": keepalive\n\n"
        finally:
            _bus.unsubscribe_tasks(q)

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.post(
    "/queue",
    response_model=JobFetchQueueOut,
    status_code=http_status.HTTP_201_CREATED,
)
async def enqueue_url(
    payload: JobFetchQueueIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JobFetchQueue:
    url = payload.url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=422, detail="URL must start with http(s)://")
    if payload.desired_status is not None:
        _validate_status(payload.desired_status)
    if payload.desired_priority:
        _validate_simple(payload.desired_priority, PRIORITIES, "priority")

    item = JobFetchQueue(
        user_id=user.id,
        url=url,
        kind="fetch",
        label=url[:512],
        desired_status=payload.desired_status,
        desired_priority=payload.desired_priority,
        desired_date_applied=payload.desired_date_applied,
        desired_date_closed=payload.desired_date_closed,
        desired_notes=payload.desired_notes,
        state="queued",
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return item


@router.delete("/queue/{item_id:int}", status_code=http_status.HTTP_204_NO_CONTENT)
async def delete_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> None:
    stmt = select(JobFetchQueue).where(
        JobFetchQueue.id == item_id, JobFetchQueue.user_id == user.id
    )
    item = (await db.execute(stmt)).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="Queue item not found")
    await db.delete(item)
    await db.commit()


class _QueueClearIn(BaseModel):
    states: list[str] = Field(min_length=1, max_length=4)


@router.post("/queue/clear")
async def clear_queue_rows(
    payload: _QueueClearIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Bulk-delete the user's queue rows in the given states with ONE
    statement. The activity feed is capped at ~200 rows, so client-side
    per-row deletion can't reach older rows — and a 2000-deep backlog
    would take 2000 DELETE round-trips anyway. `processing` is excluded:
    an in-flight row disappearing mid-handler would resurrect via the
    handler's own commit. Deleting `queued` rows is the supported way to
    abort a bulk import."""
    allowed = {"queued", "done", "error"}
    states = [s for s in payload.states if s in allowed]
    if not states:
        raise HTTPException(
            status_code=422,
            detail=f"states must be a subset of {sorted(allowed)}",
        )
    result = await db.execute(
        sa_delete(JobFetchQueue).where(
            JobFetchQueue.user_id == user.id,
            JobFetchQueue.state.in_(states),
        )
    )
    await db.commit()
    return {"deleted": result.rowcount or 0, "states": states}


# --- Excel bulk import ------------------------------------------------------


@router.get("/import-template.xlsx")
async def download_import_template(_: User = Depends(get_current_user)) -> Response:
    """Serve a pre-formatted .xlsx template for bulk-importing TrackedJobs."""
    from app.skills.excel_io import build_template_workbook

    data = build_template_workbook()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="job-search-pal-template.xlsx"',
            "Content-Length": str(len(data)),
        },
    )


@router.post("/import")
@long_running
async def import_jobs_from_xlsx(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Accept an .xlsx matching the import template and create TrackedJobs
    for each non-empty row. Returns created/skipped counts and any per-row
    errors so the user can fix and re-upload.
    """
    from app.skills.excel_io import parse_workbook

    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Uploaded file is empty")
    try:
        rows = parse_workbook(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    created: list[int] = []
    errors: list[dict] = []
    skipped_duplicates: list[dict] = []

    for row_num, row in enumerate(rows, start=2):
        title = row.get("title")
        if not title:
            errors.append({"row": row_num, "error": "Title is required"})
            continue

        status_val = row.get("status")
        if status_val and status_val not in JOB_STATUSES:
            errors.append(
                {"row": row_num, "error": f"Unknown status '{status_val}'"}
            )
            continue

        # URL dedup BEFORE we create the org or touch anything else, so a
        # bulk re-upload of the same spreadsheet is a no-op for already-
        # imported rows. Existing jobs are left untouched.
        row_url = row.get("source_url")
        if row_url:
            existing = await _find_existing_job_by_url(db, user.id, row_url)
            if existing is not None:
                skipped_duplicates.append(
                    {
                        "row": row_num,
                        "url": row_url,
                        "existing_job_id": existing.id,
                        "existing_title": existing.title,
                    }
                )
                continue

        # Resolve / create Organization by name (case-insensitive).
        org_id: Optional[int] = None
        org_name = row.pop("organization_name", None)
        if org_name:
            org = (
                await db.execute(
                    select(Organization).where(
                        func.lower(Organization.name) == org_name.strip().lower(),
                        Organization.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if org is None:
                org = Organization(name=org_name.strip(), type="company")
                db.add(org)
                await db.flush()
            org_id = org.id

        payload: dict = {"user_id": user.id, "organization_id": org_id}
        for k, v in row.items():
            if v is not None:
                payload[k] = v
        payload.setdefault("status", "to_review")
        payload.setdefault("date_discovered", date.today())

        try:
            job = TrackedJob(**payload)
            job._status_source = "import"  # type: ignore[attr-defined]
            db.add(job)
            await db.flush()
            db.add(
                ApplicationEvent(
                    tracked_job_id=job.id,
                    event_type="note",
                    event_date=datetime.now(tz=timezone.utc),
                    details_md=f"Imported from Excel with status `{job.status}`.",
                )
            )
            created.append(job.id)
        except Exception as exc:
            errors.append({"row": row_num, "error": str(exc)})

    await db.commit()
    return {
        "created": created,
        "created_count": len(created),
        "skipped_count": len(errors),
        "errors": errors,
        "skipped_duplicates": skipped_duplicates,
        "skipped_duplicate_count": len(skipped_duplicates),
    }


@router.get("/queue-import-template.xlsx")
async def download_queue_import_template(
    _: User = Depends(get_current_user),
) -> Response:
    """Serve a minimal .xlsx template for queue bulk-import: URL + optional
    applied/posted dates. Rows get pushed to the fetch queue, not created
    directly as TrackedJobs."""
    from app.skills.excel_io import build_queue_template_workbook

    data = build_queue_template_workbook()
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": 'attachment; filename="job-search-pal-queue-template.xlsx"',
            "Content-Length": str(len(data)),
        },
    )


@router.post("/queue-import")
@long_running
async def import_queue_from_xlsx(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict[str, object]:
    """Accept an .xlsx matching the queue-import template and enqueue each
    row in the fetch queue. Returns enqueued/skipped counts plus per-row
    errors for malformed URLs."""
    from app.skills.excel_io import parse_queue_workbook

    content = await file.read()
    if not content:
        raise HTTPException(status_code=422, detail="Uploaded file is empty")
    try:
        rows = parse_queue_workbook(content)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    enqueued: list[int] = []
    errors: list[dict] = []
    skipped_duplicates: list[dict] = []

    # Pass 1 — validate + dedup within the file itself. The old
    # implementation ran one dedup SELECT + flush PER ROW, which meant a
    # 2000-row upload was 4000 sequential DB round-trips inside one
    # request. Everything is batched now: validate in memory, then one
    # IN-query sweep against tracked jobs, one against already-queued
    # rows, then a single bulk INSERT.
    valid: list[tuple[int, str, dict]] = []  # (row_num, url, parsed row)
    seen_in_file: dict[str, int] = {}  # normalized url → first row_num
    for row_num, row in enumerate(rows, start=2):
        url = row.get("url")
        if not url or not isinstance(url, str):
            errors.append({"row": row_num, "error": "Job URL is required"})
            continue
        url = url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            errors.append(
                {"row": row_num, "error": f"Unrecognized URL: {url[:120]}"}
            )
            continue
        norm = _normalize_source_url(url) or url
        first_row = seen_in_file.get(norm)
        if first_row is not None:
            errors.append(
                {
                    "row": row_num,
                    "error": f"Duplicate of row {first_row} in this file",
                }
            )
            continue
        seen_in_file[norm] = row_num
        valid.append((row_num, url, row))

    # Pass 2 — batched dedup against existing TrackedJobs (all URL-form
    # candidates for every row, chunked IN queries on the indexed
    # (user_id, source_url) lookup).
    cand_by_row: dict[int, list[str]] = {
        row_num: _url_match_candidates(url) for row_num, url, _ in valid
    }
    all_cands = sorted({c for cands in cand_by_row.values() for c in cands})
    _CHUNK = 500
    existing_by_url: dict[str, tuple[int, str]] = {}
    for i in range(0, len(all_cands), _CHUNK):
        chunk = all_cands[i : i + _CHUNK]
        found = (
            await db.execute(
                select(TrackedJob.source_url, TrackedJob.id, TrackedJob.title)
                .where(
                    TrackedJob.user_id == user.id,
                    TrackedJob.deleted_at.is_(None),
                    TrackedJob.source_url.in_(chunk),
                )
            )
        ).all()
        for src_url, job_id, title in found:
            existing_by_url.setdefault(src_url, (job_id, title))

    # Pass 3 — batched dedup against rows already sitting in the queue,
    # so re-uploading a half-imported file doesn't double-enqueue (each
    # dup would otherwise burn a full Claude fetch before being caught).
    already_queued: set[str] = set()
    for i in range(0, len(all_cands), _CHUNK):
        chunk = all_cands[i : i + _CHUNK]
        found_urls = (
            await db.execute(
                select(JobFetchQueue.url).where(
                    JobFetchQueue.user_id == user.id,
                    JobFetchQueue.state.in_(("queued", "processing")),
                    JobFetchQueue.url.in_(chunk),
                )
            )
        ).scalars().all()
        already_queued.update(found_urls)

    # Pass 4 — build the survivors and insert them in one flush.
    items: list[tuple[int, JobFetchQueue]] = []
    for row_num, url, row in valid:
        cands = cand_by_row[row_num]
        dup = next(
            (existing_by_url[c] for c in cands if c in existing_by_url), None
        )
        if dup is not None:
            skipped_duplicates.append(
                {
                    "row": row_num,
                    "url": url,
                    "existing_job_id": dup[0],
                    "existing_title": dup[1],
                }
            )
            continue
        if any(c in already_queued for c in cands):
            skipped_duplicates.append(
                {
                    "row": row_num,
                    "url": url,
                    "existing_job_id": None,
                    "existing_title": "(already in the fetch queue)",
                }
            )
            continue
        items.append(
            (
                row_num,
                JobFetchQueue(
                    user_id=user.id,
                    url=url,
                    desired_date_applied=row.get("desired_date_applied"),
                    desired_date_posted=row.get("desired_date_posted"),
                    state="queued",
                    attempts=0,
                ),
            )
        )

    db.add_all(item for _, item in items)
    try:
        await db.flush()
        enqueued = [item.id for _, item in items]
    except Exception as exc:
        await db.rollback()
        errors.extend(
            {"row": row_num, "error": str(exc)} for row_num, _ in items
        )
        items = []
    await db.commit()
    return {
        "enqueued": enqueued,
        "enqueued_count": len(enqueued),
        "skipped_count": len(errors),
        "errors": errors,
        "skipped_duplicates": skipped_duplicates,
        "skipped_duplicate_count": len(skipped_duplicates),
    }


@router.post("/queue/{item_id:int}/retry", response_model=JobFetchQueueOut)
async def retry_queue_item(
    item_id: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> JobFetchQueue:
    stmt = select(JobFetchQueue).where(
        JobFetchQueue.id == item_id, JobFetchQueue.user_id == user.id
    )
    item = (await db.execute(stmt)).scalar_one_or_none()
    if item is None:
        raise HTTPException(status_code=404, detail="Queue item not found")
    if item.state == "processing":
        raise HTTPException(status_code=409, detail="Already processing")
    item.state = "queued"
    item.error_message = None
    item.attempts = 0
    item.resume_after = None
    await db.commit()
    await db.refresh(item)
    return item


@router.post("/queue/retry-failed")
async def retry_all_failed_queue_items(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Bulk re-queue every failed (`state=error`) row for the current user.
    Resets attempts + clears any error/resume_after so the worker picks
    them back up on the next claim. Returns how many were touched."""
    stmt = (
        update(JobFetchQueue)
        .where(
            JobFetchQueue.user_id == user.id,
            JobFetchQueue.state == "error",
        )
        .values(
            state="queued",
            error_message=None,
            attempts=0,
            resume_after=None,
        )
    )
    result = await db.execute(stmt)
    await db.commit()
    return {"retried": int(result.rowcount or 0)}
