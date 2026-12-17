"""Hard blockers ("vetoes") and the GO / MAYBE / NO-GO verdict.

A hard blocker is one of your preferences (or an unacceptable criterion,
or a dealbreaker line) that you've switched to "hard blocker" on
Settings → Jev scoring. Each active blocker is asked as its own yes/no
question in the same Jev call as the fit score (Jev bills by input
tokens, so extra questions are cheap), so a NO-GO can always say which
blocker fired and how sure Jev was. Structured fields that clearly
violate a hard blocker (posted salary below your floor, an unacceptable
remote policy / level / employment type) veto without asking Jev.

The verdict, in order:
  1. any hard blocker fired           → NO-GO (vetoed)
  2. a dimension below its floor      → NO-GO
  3. the apply question says no       → NO-GO
  4. a blocker Jev is unsure about,
     or apply probability below GO    → MAYBE
  5. otherwise                        → GO
Every NO-GO carries its reasons. `reverdict` re-applies the current
settings to stored answers without calling Jev, so changing a threshold,
a floor or switching a blocker off takes effect on every scored job for
free; switching a NEW blocker on needs a rescore to ask it.

Every question is user-editable (Settings → Jev scoring); {value} is
replaced with your preference value.
"""
from __future__ import annotations

from typing import Any, Optional

# key, label, where it's set, default hard?, default question
BLOCKERS: list[dict[str, Any]] = [
    {
        "key": "remote_unacceptable", "label": "Unacceptable work arrangement",
        "source": "Preferences → Remote policy (unacceptable)", "default_hard": True,
        "question": (
            "Is this job's work arrangement one the candidate will not accept: {value}? "
            "Judge from the posting text, not only job_posting.remote_policy. A fully "
            "remote role never matches 'onsite' or 'hybrid'."
        ),
    },
    {
        "key": "salary_floor", "label": "Pay below your floor",
        "source": "Preferences → Salary (unacceptable below)", "default_hard": False,
        "question": (
            "Is the most this job could pay below the candidate's hard floor of {value} "
            "per year? Answer yes only if the posting states pay and even its top end is "
            "below the floor. If pay isn't stated, answer no."
        ),
    },
    {
        "key": "experience_unacceptable", "label": "Unacceptable seniority",
        "source": "Preferences → Experience level (unacceptable)", "default_hard": False,
        "question": "Is this role's seniority one of the levels the candidate won't take: {value}?",
    },
    {
        "key": "employment_unacceptable", "label": "Unacceptable employment type",
        "source": "Preferences → Employment type (unacceptable)", "default_hard": False,
        "question": "Is this job's employment type one the candidate won't take: {value}?",
    },
    {
        "key": "travel_above", "label": "Too much travel",
        "source": "Preferences → Travel (unacceptable above)", "default_hard": False,
        "question": (
            "Does the posting require more than {value}% travel? If travel isn't "
            "mentioned, answer no."
        ),
    },
    {
        "key": "schedule_unacceptable", "label": "Unacceptable schedule",
        "source": "Preferences → Schedule (unacceptable)", "default_hard": False,
        "question": "Does the job require a schedule the candidate won't work: {value}?",
    },
    {
        "key": "benefits_required", "label": "Missing a required benefit",
        "source": "Preferences → Benefits (required)", "default_hard": False,
        "question": (
            "Does the posting show the job lacks a benefit the candidate requires: {value}? "
            "Answer yes only if the posting states or clearly implies it isn't offered "
            "(e.g. a contract with no benefits). If benefits aren't mentioned, answer no."
        ),
    },
    {
        "key": "location", "label": "Onsite/hybrid too far away",
        "source": "Preferences → Preferred locations + willing to relocate", "default_hard": False,
        "question": (
            "Is this an onsite or hybrid role located outside commuting distance of every "
            "one of the candidate's locations ({value})? The candidate won't relocate. A "
            "fully remote role is never a match."
        ),
    },
    {
        "key": "work_authorization", "label": "Citizenship / sponsorship",
        "source": "Work authorization", "default_hard": True,
        "question": (
            "Does the role require a citizenship, residency or work authorization the "
            "candidate doesn't have, or say it won't sponsor a visa the candidate needs? "
            "Candidate: {value}."
        ),
    },
    {
        "key": "clearance", "label": "Security clearance",
        "source": "Work authorization → Security clearance", "default_hard": True,
        "question": (
            "Does the role require a security clearance the candidate doesn't hold? "
            "Candidate's clearance: {value}."
        ),
    },
    {
        "key": "credentials", "label": "Required license / degree",
        "source": "Your profile (education, certifications)", "default_hard": True,
        "question": (
            "Does the role strictly REQUIRE a license, certification or degree the candidate "
            "doesn't have (see candidate_profile)? Preferred or nice-to-have qualifications "
            "don't count."
        ),
    },
    {
        "key": "dealbreaker", "label": "Dealbreaker note",
        "source": "Preferences → Dealbreakers (one per line)", "default_hard": False,
        "question": "Does this job hit the candidate's dealbreaker: \"{value}\"?",
    },
    {
        "key": "criterion", "label": "Unacceptable criterion",
        "source": "Criteria list (tier: unacceptable)", "default_hard": False,
        "question": (
            "Does this job match something the candidate refuses: {value}? For an "
            "industry, use job_posting.organization_industry, or infer the industry from "
            "the posting when it's missing."
        ),
    },
]
BLOCKER_BY_KEY = {b["key"]: b for b in BLOCKERS}

DEFAULT_TRUE = (
    "The posting clearly shows this applies to the job."
)
DEFAULT_FALSE = (
    "It doesn't apply, or the posting doesn't say enough to tell."
)
VETO_DEFAULT = 0.70
POSSIBLE_DEFAULT = 0.40
AUTO_MODES = ("off", "veto", "nogo")
# Statuses auto not-interested may move (never touches anything you've
# picked as interested or applied to).
AUTO_FROM = {"to_review", "reviewed", "watching"}
# Deterministic fit components (app/scoring/fit.py) whose "veto" verdict
# comes from structured fields — trusted without asking Jev.
DATA_VETO = {
    "salary": "salary_floor",
    "remote_policy": "remote_unacceptable",
    "experience_level": "experience_unacceptable",
    "employment_type": "employment_unacceptable",
}
MAX_QUESTION = 1500


def _num(v: Any, default: float, lo: float = 0.0, hi: float = 1.0) -> float:
    try:
        return min(max(float(v), lo), hi)
    except (TypeError, ValueError):
        return default


def clean_config(raw: Any) -> dict:
    """Validated blocker settings from the saved JSON (defaults filled)."""
    raw = raw if isinstance(raw, dict) else {}
    hard_raw = raw.get("hard") if isinstance(raw.get("hard"), dict) else {}
    q_raw = raw.get("questions") if isinstance(raw.get("questions"), dict) else {}
    crit_raw = dict(raw.get("criteria_hard")) if isinstance(raw.get("criteria_hard"), dict) else {}
    # The settings view's per-criterion list wins when it's sent back.
    for c in raw.get("criteria") or []:
        if isinstance(c, dict) and c.get("id") is not None and "hard" in c:
            crit_raw[str(c["id"])] = bool(c["hard"])
    hard = {b["key"]: bool(hard_raw.get(b["key"], b["default_hard"])) for b in BLOCKERS}
    questions = {}
    for b in BLOCKERS:
        q = str(q_raw.get(b["key"]) or "").strip()[:MAX_QUESTION]
        if q and q != b["question"]:
            questions[b["key"]] = q
    veto = _num(raw.get("veto_threshold"), VETO_DEFAULT)
    possible = _num(raw.get("possible_threshold"), POSSIBLE_DEFAULT)
    if possible >= veto:
        veto, possible = VETO_DEFAULT, POSSIBLE_DEFAULT
    mode = raw.get("auto_not_interested")
    return {
        "hard": hard,
        "questions": questions,
        "criteria_hard": {str(k): bool(v) for k, v in crit_raw.items()},
        "answer_true": str(raw.get("answer_true") or "").strip()[:600] or DEFAULT_TRUE,
        "answer_false": str(raw.get("answer_false") or "").strip()[:600] or DEFAULT_FALSE,
        "veto_threshold": round(veto, 3),
        "possible_threshold": round(possible, 3),
        "auto_not_interested": mode if mode in AUTO_MODES else "off",
    }


def criterion_hard(cfg: dict, crit_id: int, category: str) -> bool:
    """Explicit per-criterion choice, else the default: unacceptable
    industries are hard (as they always were for the apply question)."""
    v = cfg["criteria_hard"].get(str(crit_id))
    if v is not None:
        return v
    return (category or "").strip().lower() == "industry"


def _join(xs: Any) -> str:
    return ", ".join(str(x) for x in (xs or []) if str(x).strip())


def blocker_values(prefs: Any, wa: Any) -> dict[str, Optional[str]]:
    """The preference value behind each built-in blocker; None = not set,
    so the blocker can't apply and isn't asked."""
    p = prefs
    vals: dict[str, Optional[str]] = {k: None for k in BLOCKER_BY_KEY}
    if p is not None:
        if p.remote_policies_unacceptable:
            vals["remote_unacceptable"] = _join(p.remote_policies_unacceptable)
        if p.salary_unacceptable_below is not None:
            vals["salary_floor"] = f"{p.salary_currency or 'USD'} {int(float(p.salary_unacceptable_below)):,}"
        if p.experience_levels_unacceptable:
            vals["experience_unacceptable"] = _join(p.experience_levels_unacceptable)
        if p.employment_types_unacceptable:
            vals["employment_unacceptable"] = _join(p.employment_types_unacceptable)
        if p.travel_percent_unacceptable_above is not None:
            vals["travel_above"] = str(p.travel_percent_unacceptable_above)
        if p.schedules_unacceptable:
            vals["schedule_unacceptable"] = _join(p.schedules_unacceptable)
        if p.benefits_required:
            vals["benefits_required"] = _join(p.benefits_required)
        if not p.willing_to_relocate and p.preferred_locations:
            vals["location"] = _join(p.preferred_locations)
    auth = []
    if wa is not None:
        if wa.citizenship_countries:
            auth.append(f"citizen of {_join(wa.citizenship_countries)}")
        if wa.work_authorization_status:
            auth.append(f"work authorization: {wa.work_authorization_status}")
        if wa.visa_sponsorship_required_now or wa.visa_sponsorship_required_future:
            auth.append("needs visa sponsorship")
        else:
            auth.append("doesn't need sponsorship")
    if auth:
        vals["work_authorization"] = "; ".join(auth)
    if wa is not None and wa.security_clearance_level:
        vals["clearance"] = wa.security_clearance_level + ("" if wa.security_clearance_active else " (inactive)")
    else:
        vals["clearance"] = "none"
    vals["credentials"] = ""
    return vals


def active_blockers(cfg: dict, prefs: Any, wa: Any, criteria: list[Any]) -> list[dict]:
    """The hard blockers to ask about for this user right now:
    [{id, key, label, value, question}]. ids are stable per blocker so a
    stored answer can be matched to the current settings later."""
    out: list[dict] = []
    vals = blocker_values(prefs, wa)

    def q(key: str, value: str) -> str:
        return (cfg["questions"].get(key) or BLOCKER_BY_KEY[key]["question"]).replace("{value}", value)

    for b in BLOCKERS:
        k = b["key"]
        if k in ("dealbreaker", "criterion") or not cfg["hard"].get(k):
            continue
        v = vals.get(k)
        if v is None:
            continue
        out.append({"id": k, "key": k, "label": b["label"], "value": v, "question": q(k, v)})
    if cfg["hard"].get("dealbreaker") and prefs is not None and prefs.dealbreakers_notes:
        for i, line in enumerate(l.strip(" -*\t") for l in prefs.dealbreakers_notes.splitlines()):
            if line:
                out.append({"id": f"dealbreaker:{line[:80].lower()}", "key": "dealbreaker",
                            "label": f"Dealbreaker: {line[:80]}", "value": line, "question": q("dealbreaker", line)})
    for c in criteria:
        if c.tier != "unacceptable" or not criterion_hard(cfg, c.id, c.category):
            continue
        v = f"{c.category}: {c.value}" + (f" ({c.notes.strip()})" if c.notes and c.notes.strip() else "")
        out.append({"id": f"criterion:{c.id}", "key": "criterion", "label": f"{c.category}: {c.value}",
                    "category": c.category, "value": v, "question": q("criterion", v)})
    return out


def is_active(cfg: dict, blocker: dict, criteria_by_id: Optional[dict] = None) -> bool:
    """Whether a stored blocker answer still counts under the current
    settings (its blocker hasn't been switched off since)."""
    key = blocker.get("key")
    if key == "criterion":
        try:
            cid = int(str(blocker.get("id", "")).split(":", 1)[1])
        except (IndexError, ValueError):
            return False
        if criteria_by_id is not None and cid not in criteria_by_id:
            return False  # criterion deleted (or no longer unacceptable)
        cat = (criteria_by_id or {}).get(cid) or blocker.get("category") or ""
        return criterion_hard(cfg, cid, cat)
    return bool(cfg["hard"].get(key))


def reverdict(analysis: dict, cfg: dict, dims: list[dict], apply_cfg: dict,
              criteria_by_id: Optional[dict] = None) -> dict:
    """Recompute veto / recommendation / reasons from a Jev analysis's
    stored answers under the current settings. Returns the fields to
    merge into jd_analysis."""
    blockers = []
    for b in analysis.get("blockers") or []:
        b = dict(b)
        if not is_active(cfg, b, criteria_by_id):
            b["state"] = "off"
        elif b.get("source") == "data":
            b["state"] = "veto"
        else:
            p = float(b.get("p") or 0.0)
            b["state"] = ("veto" if p >= cfg["veto_threshold"]
                          else "possible" if p >= cfg["possible_threshold"] else "clear")
        blockers.append(b)
    fired = [b for b in blockers if b["state"] == "veto"]
    possible = [b for b in blockers if b["state"] == "possible"]
    reasons: list[str] = []
    for b in fired:
        how = "from the posting's details" if b.get("source") == "data" else f"Jev {round(100 * float(b.get('p') or 0))}% sure"
        reasons.append(f"Hard blocker — {b['label']} ({how})")
    scores = analysis.get("scores") or {}
    for d in dims:
        floor = int(d.get("floor") or 0)
        s = (scores.get(d["key"]) or {}).get("score")
        if floor and isinstance(s, (int, float)) and s < floor:
            reasons.append(f"{d['label']} {int(s)} is below your minimum of {floor}")
    apply_p = analysis.get("apply_probability")
    if apply_p is not None and float(apply_p) <= apply_cfg["nogo_threshold"]:
        reasons.append(f"Jev doesn't think you're a plausible hire ({round(100 * float(apply_p))}% yes)")
    if reasons:
        rec = "no-go"
    elif possible or apply_p is None or float(apply_p) < apply_cfg["go_threshold"]:
        rec = "maybe"
    else:
        rec = "go"
    return {
        "recommendation": rec,
        "veto": bool(fired),
        "blockers": blockers,
        "nogo_reasons": reasons,
        "maybe_reasons": [f"Possible blocker — {b['label']} (Jev {round(100 * float(b.get('p') or 0))}% sure)"
                          for b in possible] if rec == "maybe" else [],
    }


def data_vetoes(fit_summary: Any, cfg: dict) -> list[dict]:
    """Hard blockers violated by the job's structured fields, from the
    deterministic breakdown (fit_summary.breakdown)."""
    out = []
    for c in (fit_summary or {}).get("breakdown") or []:
        key = DATA_VETO.get(c.get("key"))
        if key and c.get("verdict") == "veto" and cfg["hard"].get(key):
            out.append({"id": f"data:{key}", "key": key, "label": BLOCKER_BY_KEY[key]["label"],
                        "value": c.get("detail"), "source": "data", "p": 1.0})
    return out


def auto_target(mode: str, status: str, verdict: dict) -> bool:
    """Should auto not-interested move this job?"""
    if status not in AUTO_FROM or mode == "off":
        return False
    if mode == "veto":
        return bool(verdict.get("veto"))
    return verdict.get("recommendation") == "no-go"
