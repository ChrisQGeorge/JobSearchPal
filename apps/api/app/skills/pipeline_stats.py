"""Lifetime pipeline stats from the job status history.

A job counts for every stage it ever reached (job_status_changes, plus its
current status and date_applied) — so an application that was interviewed
and then lost still counts as applied and interviewed. Pure functions over
plain rows; the endpoint (app/api/v1/metrics.py) loads them.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any, Iterable, Optional

APPLIED_PLUS = {"applied", "responded", "screening", "interviewing", "assessment", "offer", "won"}
RESPONDED_PLUS = {"responded", "screening", "interviewing", "assessment", "offer", "won"}
INTEREST_PLUS = {"interested", "in_progress", "awaiting_human"} | APPLIED_PLUS
ACTIVE = {"applied", "responded", "screening", "interviewing", "assessment"}
# Furthest-stage ranking (an interview is further than a take-home).
RANK = {"applied": 1, "responded": 2, "screening": 3, "assessment": 4, "interviewing": 5, "offer": 6, "won": 7}
STAGE_LABEL = {
    "applied": "Applied", "responded": "Responded", "screening": "Screening",
    "assessment": "Assessment", "interviewing": "Interview", "offer": "Offer", "won": "Won",
}
AUTO_SOURCES = {"auto_archive", "backfill_auto_archive"}
AUTO_APPLY_SOURCES = {"auto_apply", "backfill_auto_apply"}


def _aware(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, 12, tzinfo=timezone.utc)
    return None


def _pct(n: int, d: int) -> Optional[float]:
    return round(100.0 * n / d, 1) if d else None


def compute(
    jobs: Iterable[tuple],      # (id, status, date_applied)
    history: Iterable[tuple],   # (job_id, to_status, changed_at, source) — undone rows excluded
    runs: Optional[dict[str, int]] = None,  # auto-apply run counts by state
    today: Optional[date] = None,
) -> dict:
    today = today or datetime.now(timezone.utc).date()
    by_job: dict[int, list[tuple[str, datetime, str]]] = {}
    reconstructed = 0
    for jid, to, at, src in history:
        by_job.setdefault(jid, []).append((to, _aware(at), src or "app"))
        if (src or "").startswith("backfill"):
            reconstructed += 1
    for rows in by_job.values():
        rows.sort(key=lambda r: r[1] or datetime.min.replace(tzinfo=timezone.utc))

    stage_n = {k: 0 for k in ("tracked", "reviewed", "interested", *RANK)}
    outcomes = {k: 0 for k in ("active", "offer", "won", "lost", "ghosted", "withdrawn", "archived", "not_interested", "other")}
    lost_by_stage = {k: 0 for k in RANK if k != "won"}
    never_interested = {k: 0 for k in ("waiting_review", "reviewed", "not_interested_you", "not_interested_auto_apply",
                                        "archived_auto", "archived_you", "other")}
    interested_not_applied = {k: 0 for k in ("still_open", "awaiting_human", "not_interested_you",
                                              "not_interested_auto_apply", "archived_auto", "archived_you", "other")}
    closures = {k: 0 for k in ("archived_auto", "archived_you", "ghosted_auto", "ghosted_you",
                                "not_interested_auto_apply", "not_interested_you", "lost", "withdrawn")}
    to_response: list[float] = []
    to_interview: list[float] = []
    to_rejection: list[float] = []
    week0 = today - timedelta(days=today.weekday())  # this week's Monday
    weeks = [week0 - timedelta(weeks=i) for i in range(11, -1, -1)]
    weekly = {w: 0 for w in weeks}

    for jid, status, date_applied in jobs:
        rows = by_job.get(jid, [])
        reached = {r[0] for r in rows} | {status}
        if date_applied:
            reached.add("applied")
        first_at: dict[str, datetime] = {}
        for to, at, _src in rows:
            if at is not None and to not in first_at:
                first_at[to] = at
        # How the job got to where it is now (the latest move into it).
        cur_src = next((src for to, _at, src in reversed(rows) if to == status), "app")
        by_auto = cur_src in AUTO_SOURCES
        by_auto_apply = cur_src in AUTO_APPLY_SOURCES

        stage_n["tracked"] += 1
        if reached - {"to_review"}:
            stage_n["reviewed"] += 1
        applied = bool(reached & APPLIED_PLUS)
        if reached & INTEREST_PLUS:
            stage_n["interested"] += 1
        for s in RANK:
            if s in reached and (s != "applied" or applied):
                stage_n[s] += 1
        if applied and "applied" not in reached:
            stage_n["applied"] += 1

        if status == "archived":
            closures["archived_auto" if by_auto else "archived_you"] += 1
        elif status == "ghosted":
            closures["ghosted_auto" if by_auto else "ghosted_you"] += 1
        elif status == "not_interested":
            closures["not_interested_auto_apply" if by_auto_apply else "not_interested_you"] += 1
        elif status in ("lost", "withdrawn"):
            closures[status] += 1

        if applied:
            if status in ACTIVE:
                outcomes["active"] += 1
            elif status in outcomes:
                outcomes[status] += 1
            else:
                outcomes["other"] += 1
            if status in ("lost", "ghosted"):
                furthest = max((s for s in reached if s in RANK and s != "won"), key=RANK.get, default="applied")
                lost_by_stage[furthest] += 1
            applied_at = _aware(date_applied) or first_at.get("applied")
            if applied_at is not None:
                d = applied_at.date()
                wk = d - timedelta(days=d.weekday())
                if wk in weekly:
                    weekly[wk] += 1
                resp = [first_at[s] for s in RESPONDED_PLUS if s in first_at]
                if resp and min(resp) >= applied_at:
                    to_response.append((min(resp) - applied_at).total_seconds() / 86400)
                if "interviewing" in first_at and first_at["interviewing"] >= applied_at:
                    to_interview.append((first_at["interviewing"] - applied_at).total_seconds() / 86400)
                if status == "lost" and "lost" in first_at and first_at["lost"] >= applied_at:
                    to_rejection.append((first_at["lost"] - applied_at).total_seconds() / 86400)
        elif reached & INTEREST_PLUS:
            if status in ("interested", "in_progress"):
                interested_not_applied["still_open"] += 1
            elif status == "awaiting_human":
                interested_not_applied["awaiting_human"] += 1
            elif status == "not_interested":
                interested_not_applied["not_interested_auto_apply" if by_auto_apply else "not_interested_you"] += 1
            elif status == "archived":
                interested_not_applied["archived_auto" if by_auto else "archived_you"] += 1
            else:
                interested_not_applied["other"] += 1
        else:
            if status == "to_review":
                never_interested["waiting_review"] += 1
            elif status in ("reviewed", "watching"):
                never_interested["reviewed"] += 1
            elif status == "not_interested":
                never_interested["not_interested_auto_apply" if by_auto_apply else "not_interested_you"] += 1
            elif status == "archived":
                never_interested["archived_auto" if by_auto else "archived_you"] += 1
            else:
                never_interested["other"] += 1

    n_applied = stage_n["applied"]
    funnel_keys = ["tracked", "reviewed", "interested", "applied", "responded", "screening",
                   "assessment", "interviewing", "offer", "won"]
    labels = {"tracked": "Tracked", "reviewed": "Reviewed", "interested": "Interested", **STAGE_LABEL}
    med = lambda xs: round(median(xs), 1) if xs else None  # noqa: E731
    return {
        "funnel": [
            {"stage": k, "label": labels[k], "count": stage_n[k],
             "pct_of_applied": _pct(stage_n[k], n_applied) if RANK.get(k) else None,
             "pct_of_tracked": _pct(stage_n[k], stage_n["tracked"])}
            for k in funnel_keys
        ],
        "totals": stage_n,
        "rates": {
            "response": _pct(stage_n["responded"], n_applied),
            "interview": _pct(stage_n["interviewing"], n_applied),
            "offer": _pct(stage_n["offer"], n_applied),
            "interview_to_offer": _pct(stage_n["offer"], stage_n["interviewing"]),
            "interested_to_applied": _pct(n_applied, stage_n["interested"]),
        },
        "applied_outcomes": outcomes,
        "lost_by_stage": [{"stage": k, "label": STAGE_LABEL[k], "count": v} for k, v in lost_by_stage.items()],
        "never_interested": never_interested,
        "interested_not_applied": interested_not_applied,
        "closures": closures,
        "timing_days": {
            "to_first_response": med(to_response),
            "to_interview": med(to_interview),
            "to_rejection": med(to_rejection),
        },
        "weekly_applied": [{"week_start": w.isoformat(), "count": weekly[w]} for w in weeks],
        "auto_apply": runs or {},
        "reconstructed_rows": reconstructed,
    }


def reached_sets(jobs: Iterable[tuple], history: Iterable[tuple]) -> dict[int, set[str]]:
    """job id → every status it ever reached (for per-source funnels)."""
    out: dict[int, set[str]] = {}
    for jid, to, _at, _src in history:
        out.setdefault(jid, set()).add(to)
    for jid, status, date_applied in jobs:
        s = out.setdefault(jid, set())
        s.add(status)
        if date_applied:
            s.add("applied")
    return out
