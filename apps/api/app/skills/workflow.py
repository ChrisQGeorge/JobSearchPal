"""Workflow: the job pipeline, automated end to end, step by step.

  1. Import     — job sources poll on their own schedules (poller.py);
                  managed from the Workflow page.
  2. Add        — new leads that pass your lead filters are added to the
                  tracker (same path as "Add to tracker" on Job Leads).
  3. Score      — every new job is scored by Jev automatically (queue).
  4. Triage     — your rules move scored jobs waiting for review to
                  interested / not interested; everything else waits.
  5. Documents  — interested jobs get a tailored resume / cover letter.
  6. Apply      — interested jobs with their documents ready are queued
                  for auto-apply (the agent does a final on-page check
                  against your not-interested conditions first).
  7. Audit      — when auto-apply parks a job with a question, an auditor
                  looks for the answer in your saved data; if it finds it,
                  it fills in the resolution, which re-queues the job.

Event-driven, no schedule of its own (lead sources keep their polling
timers). While the workflow is on, each event triggers the next step:
  new leads imported           → add      (kick from poller._insert_leads)
  scoring finished (queue idle) → triage   (kick from the queue worker)
  a job becomes interested     → documents + apply (kick from job updates)
  a document finishes          → apply    (kick from the queue worker)
  auto-apply parks a question  → audit    (kick from autoapply.settle_job)
Kicks are debounced a few seconds so a burst (one poll's leads, one
batch's scores) is handled as one run; triage waits until the user's
fetch / score tasks are done, so "top N" is picked from the whole batch.
Turning the workflow on (or saving it) and API start-up kick every step
once to catch up. Each step can be switched off on its own. Status
changes are tagged "workflow" in the status history and can be undone
from the tracker like any bulk change.

Config lives in User.preferences["workflow"]; the last runs in
User.preferences["workflow_state"].
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.orm.attributes import flag_modified

log = logging.getLogger(__name__)

DEBOUNCE_SECONDS = 15
IDLE_RECHECK_SECONDS = 30
HISTORY_KEEP = 25
DOC_TYPES = ("resume", "cover_letter")
REC_VALUES = ("go", "maybe", "no-go")
REMOTE_VALUES = ("remote", "hybrid", "onsite", "unknown")
EVER_APPLIED = ("applied", "responded", "screening", "interviewing", "assessment", "offer", "won")
ACTIVE_APPLIED = ("applied", "responded", "screening", "interviewing", "assessment", "offer")

CONDITION_TYPES = {
    "score_min": "Jev fit score at least",
    "score_max": "Jev fit score at most",
    "recommendation": "Jev verdict is one of",
    "vetoed": "Vetoed by a hard blocker",
    "subscore_min": "A Jev subscore at least",
    "subscore_max": "A Jev subscore at most",
    "company_applied_before": "Applied to this company before (ever)",
    "company_active": "Active application at this company now",
    "remote_policy": "Work arrangement is one of",
    "title_any": "Title contains any of",
    "title_none": "Title contains none of",
    "has_salary": "Posting lists pay",
}

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "promote": {"enabled": True, "use_filters": True, "dedupe": True, "applied_before": "skip", "max_per_cycle": 200},
    "triage": {"enabled": True, "rules": []},
    "tailor": {"enabled": False, "doc_types": ["resume", "cover_letter"], "scope": "all", "n": 10,
               "min_score": 0, "max_per_cycle": 20},
    "apply": {"enabled": False, "require_docs": ["resume", "cover_letter"], "scope": "all", "n": 10,
              "min_score": 0, "auto_submit": False, "instructions": "", "max_per_cycle": 25},
    "audit": {"enabled": True},
}


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def _int(v: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def _num(v: Any, default: float, lo: float, hi: float) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


def _words(v: Any) -> list[str]:
    if isinstance(v, str):
        v = v.split(",")
    return [str(w).strip()[:80] for w in (v or []) if str(w).strip()][:50]


def _clean_condition(c: Any) -> Optional[dict]:
    if not isinstance(c, dict) or c.get("type") not in CONDITION_TYPES:
        return None
    t = c["type"]
    if t in ("score_min", "score_max"):
        return {"type": t, "value": _int(c.get("value"), 50, 0, 100)}
    if t in ("subscore_min", "subscore_max"):
        return {"type": t, "dim": str(c.get("dim") or "skills_fit")[:40], "value": _int(c.get("value"), 50, 0, 100)}
    if t == "recommendation":
        vals = [v for v in (c.get("values") or []) if v in REC_VALUES]
        return {"type": t, "values": vals or ["go"]}
    if t == "remote_policy":
        vals = [v for v in (c.get("values") or []) if v in REMOTE_VALUES]
        return {"type": t, "values": vals or ["remote"]}
    if t in ("title_any", "title_none"):
        return {"type": t, "values": _words(c.get("values"))}
    return {"type": t, "value": bool(c.get("value", True))}


def _clean_rule(r: Any, i: int) -> Optional[dict]:
    if not isinstance(r, dict):
        return None
    action = r.get("action") if r.get("action") in ("interested", "not_interested") else None
    if action is None:
        return None
    rank = r.get("rank") if isinstance(r.get("rank"), dict) else {}
    mode = rank.get("mode") if rank.get("mode") in ("top", "bottom") else None
    return {
        "id": str(r.get("id") or f"r{i}")[:40],
        "name": str(r.get("name") or "").strip()[:120],
        "enabled": bool(r.get("enabled", True)),
        "action": action,
        "conditions": [c for c in (_clean_condition(x) for x in (r.get("conditions") or [])[:12]) if c],
        "rank": {"mode": mode, "n": _int(rank.get("n"), 5, 1, 500)} if mode else {"mode": None, "n": 5},
    }


def clean_config(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}

    def sect(k: str) -> dict:
        v = raw.get(k)
        return {**DEFAULTS[k], **(v if isinstance(v, dict) else {})}

    p, t, d, a, au = sect("promote"), sect("triage"), sect("tailor"), sect("apply"), sect("audit")
    return {
        "enabled": bool(raw.get("enabled", False)),
        "promote": {
            "enabled": bool(p["enabled"]), "use_filters": bool(p["use_filters"]), "dedupe": bool(p["dedupe"]),
            "applied_before": p["applied_before"] if p["applied_before"] in ("skip", "dismiss", "add") else "skip",
            "max_per_cycle": _int(p["max_per_cycle"], 200, 1, 500),
        },
        "triage": {
            "enabled": bool(t["enabled"]),
            "rules": [r for r in (_clean_rule(x, i) for i, x in enumerate((t.get("rules") or [])[:30])) if r],
        },
        "tailor": {
            "enabled": bool(d["enabled"]),
            "doc_types": [x for x in (d.get("doc_types") or []) if x in DOC_TYPES] or ["resume"],
            "scope": "top" if d["scope"] == "top" else "all",
            "n": _int(d["n"], 10, 1, 500), "min_score": _int(d["min_score"], 0, 0, 100),
            "max_per_cycle": _int(d["max_per_cycle"], 20, 1, 200),
        },
        "apply": {
            "enabled": bool(a["enabled"]),
            "require_docs": [x for x in (a.get("require_docs") or []) if x in DOC_TYPES],
            "scope": "top" if a["scope"] == "top" else "all",
            "n": _int(a["n"], 10, 1, 500), "min_score": _int(a["min_score"], 0, 0, 100),
            "auto_submit": bool(a["auto_submit"]),
            "instructions": str(a.get("instructions") or "").strip()[:4000],
            "max_per_cycle": _int(a["max_per_cycle"], 25, 1, 200),
        },
        "audit": {"enabled": bool(au["enabled"])},
    }


def get_config(user: Any) -> dict:
    return clean_config((user.preferences or {}).get("workflow"))


def get_state(user: Any) -> dict:
    st = (user.preferences or {}).get("workflow_state")
    return st if isinstance(st, dict) else {}


def _set_pref(user: Any, key: str, value: Any) -> None:
    prefs = dict(user.preferences or {})
    prefs[key] = value
    user.preferences = prefs
    flag_modified(user, "preferences")


def save_config(user: Any, raw: Any) -> dict:
    cfg = clean_config(raw)
    _set_pref(user, "workflow", cfg)
    return cfg


def _record(user: Any, entry: dict) -> None:
    st = dict(get_state(user))
    hist = list(st.get("history") or [])
    hist.insert(0, entry)
    st["history"] = hist[:HISTORY_KEEP]
    st["last_run_at"] = entry["at"]
    _set_pref(user, "workflow_state", st)


def _did_something(steps: dict) -> bool:
    for v in steps.values():
        if isinstance(v, list) and v:
            return True
        if isinstance(v, dict) and (v.get("error") or any(
            isinstance(v.get(k), int) and v.get(k)
            for k in ("added", "dismissed_applied_before", "interested", "not_interested", "queued", "failed")
        )):
            return True
    return False


# ---------------------------------------------------------------------------
# Shared lookups
# ---------------------------------------------------------------------------

def _score(job: Any) -> Optional[float]:
    fs = job.fit_summary if isinstance(job.fit_summary, dict) else {}
    s = fs.get("score")
    return float(s) if isinstance(s, (int, float)) else None


def _jev(job: Any) -> dict:
    jda = job.jd_analysis if isinstance(job.jd_analysis, dict) else {}
    return jda if jda.get("engine") == "jev" else {}


async def _company_sets(db: Any, user_id: int) -> tuple[dict[str, set[int]], dict[str, set[int]], dict[int, str]]:
    """(company → job ids ever applied to, company → job ids with an active
    application, org id → company key). Company = normalized org name."""
    from app.api.v1.jobs import _company_key
    from app.models.jobs import JobStatusChange, Organization, TrackedJob

    orgs = {
        oid: _company_key(name)
        for oid, name in (
            await db.execute(
                select(Organization.id, Organization.name)
                .join(TrackedJob, TrackedJob.organization_id == Organization.id)
                .where(TrackedJob.user_id == user_id).distinct()
            )
        ).all()
    }
    hist = select(JobStatusChange.tracked_job_id).where(
        JobStatusChange.user_id == user_id, JobStatusChange.undone.is_(False),
        JobStatusChange.to_status.in_(EVER_APPLIED),
    )
    rows = (
        await db.execute(
            select(TrackedJob.id, TrackedJob.organization_id, TrackedJob.status).where(
                TrackedJob.user_id == user_id, TrackedJob.deleted_at.is_(None),
                TrackedJob.organization_id.is_not(None),
                or_(TrackedJob.date_applied.is_not(None), TrackedJob.status.in_(EVER_APPLIED),
                    TrackedJob.id.in_(hist)),
            )
        )
    ).all()
    ever: dict[str, set[int]] = {}
    active: dict[str, set[int]] = {}
    for jid, oid, status in rows:
        key = orgs.get(oid) or f"#{oid}"
        ever.setdefault(key, set()).add(jid)
        if status in ACTIVE_APPLIED:
            active.setdefault(key, set()).add(jid)
    return ever, active, orgs


def _matches(c: dict, job: Any, ctx: dict) -> bool:
    t = c["type"]
    jev = _jev(job)
    score = _score(job)
    if t == "score_min":
        return score is not None and score >= c["value"]
    if t == "score_max":
        return score is not None and score <= c["value"]
    if t == "recommendation":
        return jev.get("recommendation") in c["values"]
    if t == "vetoed":
        return bool(jev.get("veto")) == c["value"]
    if t in ("subscore_min", "subscore_max"):
        s = ((jev.get("scores") or {}).get(c["dim"]) or {}).get("score")
        if not isinstance(s, (int, float)):
            return False
        return s >= c["value"] if t == "subscore_min" else s <= c["value"]
    if t in ("company_applied_before", "company_active"):
        key = ctx["orgs"].get(job.organization_id) or (f"#{job.organization_id}" if job.organization_id else "")
        pool = (ctx["ever"] if t == "company_applied_before" else ctx["active"]).get(key, set())
        return bool(key and (pool - {job.id})) == c["value"]
    if t == "remote_policy":
        return (job.remote_policy or "unknown") in c["values"]
    title = (job.title or "").lower()
    if t == "title_any":
        return any(w.lower() in title for w in c["values"])
    if t == "title_none":
        return not any(w.lower() in title for w in c["values"])
    if t == "has_salary":
        return (job.salary_min is not None or job.salary_max is not None) == c["value"]
    return False


def plan_triage(rules: list[dict], pool: list[Any], ctx: dict) -> list[tuple[Any, dict]]:
    """[(job, rule)] — rules run top to bottom and a job takes the first
    rule it matches; a rule with top/bottom N keeps only the N best/worst
    (by Jev fit score) of the jobs still unassigned that match it."""
    remaining = list(pool)
    out: list[tuple[Any, dict]] = []
    for rule in rules:
        if not rule["enabled"] or not rule["conditions"] and not rule["rank"]["mode"]:
            continue  # an empty rule would sweep everything
        hit = [j for j in remaining if all(_matches(c, j, ctx) for c in rule["conditions"])]
        mode = rule["rank"]["mode"]
        if mode:
            hit = [j for j in hit if _score(j) is not None]
            hit.sort(key=lambda j: _score(j) or 0, reverse=(mode == "top"))
            hit = hit[: rule["rank"]["n"]]
        ids = {j.id for j in hit}
        out.extend((j, rule) for j in hit)
        remaining = [j for j in remaining if j.id not in ids]
    return out


async def _doc_states(db: Any, user_id: int, job_ids: list[int]) -> dict[tuple[int, str], str]:
    """(job id, doc type) → ready | generating | error for the newest
    document of each type."""
    from app.models.documents import GeneratedDocument

    if not job_ids:
        return {}
    rows = (
        await db.execute(
            select(GeneratedDocument.tracked_job_id, GeneratedDocument.doc_type,
                   GeneratedDocument.content_md.is_not(None), GeneratedDocument.content_structured,
                   GeneratedDocument.version, GeneratedDocument.id)
            .where(GeneratedDocument.user_id == user_id, GeneratedDocument.deleted_at.is_(None),
                   GeneratedDocument.tracked_job_id.in_(job_ids), GeneratedDocument.doc_type.in_(DOC_TYPES))
        )
    ).all()
    newest: dict[tuple[int, str], tuple] = {}
    for jid, dt, has_md, structured, ver, did in rows:
        k = (jid, dt)
        if k not in newest or (ver or 0, did) > newest[k][:2]:
            newest[k] = (ver or 0, did, has_md, structured)
    out = {}
    for k, (_v, _id, has_md, structured) in newest.items():
        status = (structured or {}).get("status") if isinstance(structured, dict) else None
        if status == "generating":
            out[k] = "generating"
        elif status == "error" or not has_md:
            out[k] = "error"
        else:
            out[k] = "ready"
    return out


def _ranked(jobs: list[Any], scope: str, n: int, min_score: int) -> list[Any]:
    """Interested jobs in score order, limited to the top N overall when
    scope is "top", and to those at or above min_score."""
    js = sorted(jobs, key=lambda j: _score(j) if _score(j) is not None else -1, reverse=True)
    if scope == "top":
        js = js[:n]
    if min_score:
        js = [j for j in js if (_score(j) or 0) >= min_score]
    return js


# ---------------------------------------------------------------------------
# Steps
# ---------------------------------------------------------------------------

async def step_promote(db: Any, user: Any, cfg: dict, dry_run: bool = False) -> dict:
    from app.api.v1.sources import LeadActionIn, LeadFilterIn, _lead_where, lead_bulk_action
    from app.models.sources import JobLead

    p = cfg["promote"]
    f = LeadFilterIn(state="new", use_filters=p["use_filters"], dedupe=p["dedupe"],
                     hide_applied=p["applied_before"] != "add")
    ids = list((await db.execute(
        select(JobLead.id).where(*_lead_where(user.id, f)).order_by(JobLead.id.desc()).limit(p["max_per_cycle"])
    )).scalars())
    dismissed = 0
    if p["applied_before"] == "dismiss":
        from app.api.v1.sources import _applied_before

        ab = LeadFilterIn(state="new", use_filters=p["use_filters"])
        ab_ids = list((await db.execute(
            select(JobLead.id).where(*_lead_where(user.id, ab), _applied_before(user.id)).limit(500)
        )).scalars())
        if ab_ids and not dry_run:
            out = await lead_bulk_action(LeadActionIn(ids=ab_ids, action="dismissed"), db=db, user=user)
            dismissed = out.dismissed
        else:
            dismissed = len(ab_ids)
    if dry_run or not ids:
        return {"would_add" if dry_run else "added": len(ids), "dismissed_applied_before": dismissed}
    out = await lead_bulk_action(LeadActionIn(ids=ids, action="review", include_duplicates=p["dedupe"]), db=db, user=user)
    return {"added": out.promoted, "failed": len(out.failed_ids), "dismissed_applied_before": dismissed}


async def step_triage(db: Any, user: Any, cfg: dict, dry_run: bool = False) -> dict:
    from app.api.v1.jobs import bulk_set_status
    from app.models.jobs import TrackedJob

    rules = cfg["triage"]["rules"]
    pool = list((await db.execute(
        select(TrackedJob).where(
            TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None), TrackedJob.status == "to_review",
            TrackedJob.jd_analysis["engine"].as_string() == "jev",
        )
    )).scalars())
    pool = [j for j in pool if _score(j) is not None]
    ever, active, orgs = await _company_sets(db, user.id)
    plan = plan_triage(rules, pool, {"ever": ever, "active": active, "orgs": orgs})
    by_rule: dict[str, int] = {}
    for _j, r in plan:
        label = r["name"] or r["id"]
        by_rule[label] = by_rule.get(label, 0) + 1
    to = {"interested": [j.id for j, r in plan if r["action"] == "interested"],
          "not_interested": [j.id for j, r in plan if r["action"] == "not_interested"]}
    out: dict[str, Any] = {"pool": len(pool), "by_rule": by_rule}
    if dry_run:
        out["would_interest"] = len(to["interested"])
        out["would_not_interest"] = len(to["not_interested"])
        out["preview"] = [
            {"id": j.id, "title": j.title, "score": _score(j), "action": r["action"], "rule": r["name"] or r["id"]}
            for j, r in plan[:200]
        ]
        return out
    await db.commit()
    for status, ids in to.items():
        if ids:
            res = await bulk_set_status(db, user, ids, status, source="workflow")
            out[status] = res["updated"]
            if res.get("op_id"):
                out.setdefault("undo_ops", []).append(res["op_id"])
    out["waiting"] = len(pool) - len(plan)
    return out


async def step_tailor(db: Any, user: Any, cfg: dict, dry_run: bool = False) -> dict:
    from fastapi import HTTPException

    from app.api.v1.documents import TailorAnyIn, tailor_any
    from app.models.jobs import TrackedJob

    t = cfg["tailor"]
    jobs = list((await db.execute(
        select(TrackedJob).where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None),
                                 TrackedJob.status == "interested")
    )).scalars())
    chosen = _ranked(jobs, t["scope"], t["n"], t["min_score"])
    states = await _doc_states(db, user.id, [j.id for j in chosen])
    todo: list[tuple[int, str, str]] = []
    skipped_errors = 0
    for j in chosen:
        for dt in t["doc_types"]:
            st = states.get((j.id, dt))
            if st == "error":
                skipped_errors += 1  # a failed draft is left for you; never retried automatically
            elif st is None:
                todo.append((j.id, dt, j.title or ""))
    todo = todo[: t["max_per_cycle"]]
    out: dict[str, Any] = {"eligible_jobs": len(chosen), "skipped_failed_drafts": skipped_errors}
    if dry_run:
        out["would_tailor"] = len(todo)
        return out
    started = failed = 0
    await db.commit()
    for jid, dt, _title in todo:
        try:
            await tailor_any(jid, TailorAnyIn(doc_type=dt), db=db, user=user)
            started += 1
        except HTTPException as exc:
            failed += 1
            log.info("workflow tailor %s/%s refused: %s", jid, dt, exc.detail)
            await db.rollback()
    out.update({"queued": started, "failed": failed})
    return out


async def step_apply(db: Any, user: Any, cfg: dict, dry_run: bool = False) -> dict:
    from fastapi import HTTPException

    from app.api.v1.autoapply import StartIn, start_run
    from app.models.autoapply import ApplyRun
    from app.models.jobs import TrackedJob

    a = cfg["apply"]
    tried = select(ApplyRun.tracked_job_id).where(ApplyRun.user_id == user.id)
    jobs = list((await db.execute(
        select(TrackedJob).where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None),
                                 TrackedJob.status == "interested")
    )).scalars())
    chosen = _ranked(jobs, a["scope"], a["n"], a["min_score"])
    already = set((await db.execute(tried)).scalars())
    states = await _doc_states(db, user.id, [j.id for j in chosen])
    ready = [j for j in chosen if j.id not in already
             and all(states.get((j.id, dt)) == "ready" for dt in a["require_docs"])]
    waiting_docs = sum(1 for j in chosen if j.id not in already) - len(ready)
    ready = ready[: a["max_per_cycle"]]
    out: dict[str, Any] = {"eligible_jobs": len(chosen), "waiting_for_documents": waiting_docs}
    if dry_run:
        out["would_queue"] = len(ready)
        return out
    queued = failed = 0
    await db.commit()
    for j in ready:
        try:
            await start_run(j.id, StartIn(instructions=a["instructions"] or None, auto_submit=a["auto_submit"]),
                            db=db, user=user)
            queued += 1
        except HTTPException as exc:
            failed += 1
            log.info("workflow apply %s refused: %s", j.id, exc.detail)
            await db.rollback()
    out.update({"queued": queued, "failed": failed})
    return out


STEPS = {"promote": step_promote, "triage": step_triage, "tailor": step_tailor, "apply": step_apply}


async def run_cycle(user_id: int, trigger: str = "schedule", only: Optional[list[str]] = None,
                    dry_run: bool = False) -> dict:
    """Run the cycle steps in order (or just `only`). Each step gets a fresh
    session and its errors are recorded without stopping the rest."""
    from app.models.user import User

    Session = _session()
    async with Session() as db:
        user = await db.get(User, user_id)
        if user is None:
            return {}
        cfg = get_config(user)
    started = datetime.now(timezone.utc)
    results: dict[str, Any] = {}
    for key, fn in STEPS.items():
        if only and key not in only:
            continue
        if not cfg[key]["enabled"] and not only:
            results[key] = {"skipped": "step off"}
            continue
        try:
            async with Session() as db:
                user = await db.get(User, user_id)
                results[key] = await fn(db, user, cfg, dry_run)
        except Exception as exc:  # noqa: BLE001 — one step failing mustn't stop the others
            log.exception("workflow step %s failed for user %s", key, user_id)
            results[key] = {"error": f"{type(exc).__name__}: {exc}"[:400]}
    entry = {"at": started.isoformat(timespec="seconds"), "trigger": trigger, "dry_run": dry_run, "steps": results}
    # Event runs that changed nothing aren't worth a history line.
    if not dry_run and (trigger == "manual" or _did_something(results)):
        async with Session() as db:
            user = await db.get(User, user_id)
            _record(user, entry)
            await db.commit()
    return entry


# ---------------------------------------------------------------------------
# Step 7 — question auditor
# ---------------------------------------------------------------------------

HUMAN_AUDIT_PROMPT = """You are auditing a question an automated job-application agent couldn't answer. The agent stopped and handed the job to the applicant. Your job: decide whether the answer is already in the applicant's saved data below, and if so, write it.

THE AGENT'S QUESTION / REASON:
{question}

THE JOB:
{job_block}

THE APPLICANT'S SAVED DATA (profile, work authorization, preferences, standard answers, history):
{materials}

SAVED ANSWERS TO EARLIER APPLICATION QUESTIONS:
{answers}

Rules:
- Answer ONLY from the data above. Never guess, never invent facts, dates, numbers or opinions. If the data doesn't clearly settle a point, it isn't answerable.
- If the question needs a person to act in the browser (CAPTCHA, an email/SMS code, logging in, creating or resetting an account, a broken page), it isn't answerable — say so in notes.
- If several things are asked, answer only when you can answer ALL of them; otherwise list what's missing in notes.
- The answer is passed to the agent's next attempt verbatim, so write it as direct instructions: "Q: … → A: …" lines.

Reply with ONE JSON object and nothing else:
{{"answerable": true|false, "resolution": "<the answers, or empty>", "notes": "<one or two sentences: what you found, or what's missing and why>"}}
"""


def _session():
    from app.core.database import BgSessionLocal

    return BgSessionLocal


def _parse_json(text: str) -> Optional[dict]:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        v = json.loads(m.group(0))
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


async def audit_one(user_id: int, job_id: int, run_id: int) -> dict:
    """Audit one parked auto-apply question. Records the outcome on the run
    (result.audit) so each park is audited once; when answerable, saves
    the resolution on the job — which re-queues it for auto-apply."""
    from app.api.v1.autoapply import requeue_after_resolution
    from app.models.autoapply import ApplyRun
    from app.models.jobs import TrackedJob
    from app.models.user import User
    from app.skills import autoapply as aa
    from app.skills.prompt_registry import render_prompt
    from app.skills.runner import run_claude_prompt

    Session = _session()
    async with Session() as db:
        run = await db.get(ApplyRun, run_id)
        job = await db.get(TrackedJob, job_id)
        if run is None or job is None:
            return {"skipped": "gone"}
        park = (run.result or {}).get("park") or {}
        question = (job.awaiting_human_reason or "").split(":", 1)[-1].strip()
        if park.get("in_browser"):
            audit = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "answerable": False,
                     "notes": "Site problem (needs someone in the browser) — not something saved data can answer."}
            run.result = {**(run.result or {}), "audit": audit}
            await db.commit()
            return audit
        m = await aa.build_materials(db, user_id, job, {})
        answers = await aa.recall_answers(db, user_id, question[:300])
        org = (m.get("job") or {}).get("company") or ""
        job_block = f"{job.title or ''}" + (f" at {org}" if org else "")
        lean = {k: v for k, v in m.items() if k not in ("job", "files", "cover_letter_text")}
        materials = json.dumps(lean, default=str, ensure_ascii=False)[:60_000]
        rendered = render_prompt("human_audit", {
            "question": question[:6000], "job_block": job_block,
            "materials": materials, "answers": json.dumps(answers, default=str, ensure_ascii=False)[:15_000],
        })
        await db.commit()
    # No DB session held during the model call. One attempt only.
    try:
        res = await run_claude_prompt(rendered.text, action="human_audit", timeout_seconds=240)
        verdict = _parse_json(res.result) or {}
    except Exception as exc:  # noqa: BLE001
        verdict = {"answerable": False, "notes": f"Auditor failed: {type(exc).__name__}: {exc}"[:300], "error": True}
    resolution = str(verdict.get("resolution") or "").strip()
    answerable = bool(verdict.get("answerable")) and bool(resolution)
    audit = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "answerable": answerable,
             "notes": str(verdict.get("notes") or "")[:1000]}
    async with Session() as db:
        run = await db.get(ApplyRun, run_id)
        job = await db.get(TrackedJob, job_id)
        user = await db.get(User, user_id)
        if run is None or job is None or user is None:
            return audit
        run.result = {**(run.result or {}), "audit": {**audit, "resolution": resolution if answerable else None}}
        still_waiting = job.status == "awaiting_human" and not (job.awaiting_human_resolution or "").strip()
        if answerable and still_waiting:
            job.awaiting_human_resolution = f"[Answered automatically from your saved data — check it]\n{resolution}"[:8000]
            await db.commit()
            rid = await requeue_after_resolution(db, user, job)
            audit["requeued_run"] = rid
        elif still_waiting and audit["notes"]:
            reason = job.awaiting_human_reason or ""
            if "\n\nAuditor:" not in reason:
                job.awaiting_human_reason = f"{reason}\n\nAuditor: {audit['notes']}"[:8000]
            await db.commit()
        else:
            await db.commit()
    return audit


async def audit_pending(user_id: int, limit: int = 3) -> list[dict]:
    """Audit parked auto-apply questions not audited yet (oldest first)."""
    from app.models.autoapply import ApplyRun
    from app.models.jobs import TrackedJob

    Session = _session()
    async with Session() as db:
        jobs = (await db.execute(
            select(TrackedJob.id).where(
                TrackedJob.user_id == user_id, TrackedJob.deleted_at.is_(None),
                TrackedJob.status == "awaiting_human",
                TrackedJob.awaiting_human_reason.like("Auto-apply run #%"),
                or_(TrackedJob.awaiting_human_resolution.is_(None), TrackedJob.awaiting_human_resolution == ""),
            )
        )).scalars().all()
        todo: list[tuple[int, int]] = []
        for jid in jobs:
            run = (await db.execute(
                select(ApplyRun).where(ApplyRun.tracked_job_id == jid, ApplyRun.state == "needs_human")
                .order_by(ApplyRun.id.desc()).limit(1)
            )).scalar_one_or_none()
            if run is not None and not (run.result or {}).get("audit"):
                todo.append((jid, run.id))
        await db.commit()
    out = []
    for jid, rid in todo[:limit]:
        out.append({"job_id": jid, "run_id": rid, **(await audit_one(user_id, jid, rid))})
    return out


# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------

ALL_STEPS = ("promote", "triage", "tailor", "apply", "audit")
_PENDING: dict[int, dict[str, float]] = {}   # user → step → time of latest kick
_WAKE: Optional[asyncio.Event] = None
RUNNING: set[int] = set()
# Users with the workflow on (loaded at start-up, updated on save); kicks
# for anyone else are dropped at once. None = not loaded yet (keep all).
_ENABLED: Optional[set[int]] = None


def set_enabled(user_id: int, on: bool) -> None:
    if _ENABLED is not None:
        (_ENABLED.add if on else _ENABLED.discard)(int(user_id))


def kick(user_id: Optional[int], *steps: str) -> None:
    """Something happened that the next workflow step should react to.
    Cheap and safe to call from anywhere in the API process (whether or
    not the workflow is on — the loop checks); never raises."""
    if not user_id or (_ENABLED is not None and int(user_id) not in _ENABLED):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    now = loop.time()
    pend = _PENDING.setdefault(int(user_id), {})
    for st in steps or ALL_STEPS:
        if st in ALL_STEPS:
            pend[st] = now
    if _WAKE is not None:
        _WAKE.set()


async def _scoring_busy(user_id: int) -> bool:
    """Fetch / score tasks still queued or running for this user — triage
    waits for the batch so top / bottom N sees all of it."""
    from sqlalchemy import func

    from app.models.jobs import JobFetchQueue

    async with _session()() as db:
        n = (await db.execute(
            select(func.count()).select_from(JobFetchQueue).where(
                JobFetchQueue.user_id == user_id, JobFetchQueue.kind.in_(("fetch", "score")),
                JobFetchQueue.state.in_(("queued", "running")),
            )
        )).scalar_one()
        await db.commit()
    return bool(n)


async def _handle(user_id: int, due: list[str]) -> None:
    from app.models.user import User

    async with _session()() as db:
        user = await db.get(User, user_id)
        cfg = get_config(user) if user is not None else None
        await db.commit()
    if not cfg or not cfg["enabled"]:
        return
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if "audit" in due and cfg["audit"]["enabled"]:
        done = await audit_pending(user_id)
        if done:
            async with _session()() as db:
                u = await db.get(User, user_id)
                _record(u, {"at": now, "trigger": "question parked", "steps": {"audit": done}})
                await db.commit()
    steps = [s for s in ("promote", "triage", "tailor", "apply") if s in due and cfg[s]["enabled"]]
    if steps:
        names = {"promote": "new leads", "triage": "scoring finished", "tailor": "job became interested",
                 "apply": "documents ready"}
        res = await run_cycle(user_id, ", ".join(names[s] for s in steps), steps)
        st = res.get("steps") or {}
        # Chain: triage that marked jobs interested → documents + apply.
        if (st.get("triage") or {}).get("interested"):
            kick(user_id, "tailor", "apply")


async def _drain() -> None:
    """Handle every user's kicks that have settled for DEBOUNCE_SECONDS
    (triage also waits for that user's scoring to finish)."""
    loop = asyncio.get_running_loop()
    now = loop.time()
    for uid in list(_PENDING):
        if uid in RUNNING:
            continue
        pend = _PENDING.get(uid) or {}
        due = [s for s, at in pend.items() if now - at >= DEBOUNCE_SECONDS]
        if "triage" in due and await _scoring_busy(uid):
            due.remove("triage")
        if not due:
            continue
        for s in due:
            pend.pop(s, None)
        if not pend:
            _PENDING.pop(uid, None)
        RUNNING.add(uid)
        try:
            await _handle(uid, due)
        except Exception:  # noqa: BLE001
            log.exception("workflow run failed for user %s (%s)", uid, due)
        finally:
            RUNNING.discard(uid)


async def _kick_enabled_users() -> None:
    global _ENABLED
    from app.models.user import User

    async with _session()() as db:
        users = (await db.execute(select(User))).scalars().all()
        ids = [u.id for u in users if get_config(u)["enabled"]]
        await db.commit()
    _ENABLED = set(ids)
    for uid in ids:
        kick(uid)


async def run_forever() -> None:
    global _WAKE
    _WAKE = asyncio.Event()
    await asyncio.sleep(20)  # let the API finish starting
    try:
        await _kick_enabled_users()  # catch up on anything missed while down
    except Exception:  # noqa: BLE001
        log.exception("workflow start-up kick failed")
    while True:
        try:
            # Wake on a kick; re-check pending ones (debounce, scoring
            # still busy) every few seconds while any are waiting.
            timeout = 5 if _PENDING else IDLE_RECHECK_SECONDS
            try:
                await asyncio.wait_for(_WAKE.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            _WAKE.clear()
            await _drain()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("workflow loop failed")
            await asyncio.sleep(5)
