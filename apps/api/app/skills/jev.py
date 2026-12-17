"""TypeSafe Jev (System One) client for job-fit scoring.

Jev is an evaluation model: instead of generating text, it answers typed
questions about an input "state" with calibrated probabilities. That
maps cleanly onto initial job scoring — we hand it the posting plus the
candidate profile and ask for (a) a 5-level fit score and (b) a yes/no
"worth applying" judgment, and get back numbers with confidence instead
of prose. No reasons text is produced by design.

API (docs.typesafe.ai/api):
  POST https://api.typesafe.ai/v1/systemone
  Authorization: Bearer <key>
  body: {"state": ..., "model": "jev-latest", "questions": {...}}
  response: {"answers": {key: {type, score|noul, probabilities,
             confidence, legend}}, "usage": {...}}

The API key is a per-user ApiCredential row (provider "typesafe_jev"),
managed on Settings → API Keys — never hardcoded, never in env.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

# ApiCredential provider key — keep in sync with KNOWN_PROVIDERS in
# web/src/app/(app)/settings/_panels/SettingsPanels.tsx.
JEV_PROVIDER = "typesafe_jev"

_API_URL = "https://api.typesafe.ai/v1/systemone"
_MODEL = "jev-latest"

# Five scored dimensions, asked in ONE call (Jev takes a map of typed
# questions). Each has 5 ordered levels, worst → best; the answer's
# probability-weighted position rescales to 0-100 and the overall
# fit_score is the plain average of the five. Keys land in
# jd_analysis["scores"] — keep in sync with the labels in
# web/src/app/(app)/jobs/[id]/page.tsx (JdAnalysisBody).
SCORE_DIMENSIONS: list[tuple[str, str]] = [
    ("skills_fit", "Skills & requirements"),
    ("job_quality", "Job quality"),
    ("location_fit", "Location"),
    ("career_fit", "Career trajectory"),
    ("posting_quality", "Posting credibility"),
]

_QUESTIONS: dict[str, Any] = {
    "skills_fit": {
        "type": "score",
        "instructions": (
            "Rate how well the candidate meets this posting's stated "
            "requirements: required and nice-to-have skills, education, "
            "certifications, domain experience, and years/level of "
            "experience."
        ),
        "criteria": [
            "Lacks most required skills and the education/experience bar; "
            "would be screened out immediately.",
            "A few transferable skills but major gaps in the required "
            "skills, education, or experience level.",
            "Meets roughly half the requirements; real ramp-up needed on "
            "the rest.",
            "Meets most required skills and the experience band; remaining "
            "gaps are minor or clearly learnable.",
            "Meets or exceeds essentially every stated requirement; reads "
            "like the target candidate.",
        ],
    },
    "job_quality": {
        "type": "score",
        "instructions": (
            "Rate the quality of the job itself for this candidate: posted "
            "compensation vs. their salary preferences, benefits vs. their "
            "required/preferred benefits, travel burden, employment type, "
            "and overall working conditions implied by the posting. Judge "
            "only what the posting states or clearly implies."
        ),
        "criteria": [
            "Clearly poor: pay below the candidate's unacceptable floor, "
            "heavy travel, or exploitative terms.",
            "Below the candidate's stated needs on pay, benefits, or "
            "conditions in a significant way.",
            "Adequate: roughly meets the acceptable minimums with nothing "
            "compelling beyond them.",
            "Good: meets the acceptable bar and several preferences "
            "(target pay range, benefits, low travel).",
            "Excellent: meets or beats the preferred targets across pay, "
            "benefits, and conditions.",
        ],
    },
    "location_fit": {
        "type": "score",
        "instructions": (
            "Rate the location/logistics fit. IMPORTANT: if the job is "
            "remote (see job_posting.remote_policy) and the candidate "
            "accepts remote work, location fit is PERFECT regardless of "
            "the city listed on the posting — for remote roles the posted "
            "location is just the employer's office, not where the "
            "candidate must live. Judge geography only for onsite or "
            "hybrid roles: are they in or near one of the candidate's "
            "preferred locations, or is the candidate willing to "
            "relocate?"
        ),
        "criteria": [
            "Hard conflict: an ONSITE or HYBRID role far outside every "
            "preferred location with no relocation willingness, or a "
            "workplace policy the candidate lists as unacceptable. Never "
            "this level for a remote role the candidate accepts.",
            "Poor: onsite/hybrid with a commuting or relocation burden "
            "the candidate has not signaled willingness to accept.",
            "Workable: onsite/hybrid within reach of a preferred "
            "location, with some friction.",
            "Good: onsite/hybrid comfortably in a preferred location, or "
            "an accepted remote policy with minor caveats (e.g. "
            "occasional office days).",
            "Ideal: a REMOTE role and the candidate accepts remote (the "
            "posted office city is irrelevant), or onsite/hybrid exactly "
            "in a preferred location.",
        ],
    },
    "career_fit": {
        "type": "score",
        "instructions": (
            "Rate how well this role advances the candidate's career "
            "trajectory: seniority alignment with their history (neither a "
            "big step down nor an unrealistic jump), growth potential, and "
            "consistency with the direction their recent roles and stated "
            "preferences point."
        ),
        "criteria": [
            "A clear step backward or sideways into a dead end for this "
            "candidate's trajectory.",
            "Mild regression or stagnation; little growth on offer.",
            "Lateral move: sustains the trajectory without advancing it.",
            "Solid step: appropriate seniority with room to grow in the "
            "candidate's direction.",
            "Strong career move: right seniority and clear advancement "
            "along the candidate's trajectory.",
        ],
    },
    "posting_quality": {
        "type": "score",
        "instructions": (
            "Rate the credibility and quality of the posting itself, "
            "independent of the candidate: specificity of scope and "
            "responsibilities, disclosed compensation, realistic "
            "requirements, and absence of ghost-job or spam signals "
            "(vague everything, buzzword soup, always-hiring evergreen "
            "reqs, MLM/commission-only patterns)."
        ),
        "criteria": [
            "Reads like spam or a ghost job: vague, contradictory, or "
            "bait-style posting.",
            "Multiple red flags: undisclosed comp plus vague scope or "
            "inflated requirement lists.",
            "Ordinary posting: some vagueness, nothing alarming.",
            "Solid posting: concrete responsibilities and requirements, "
            "mostly transparent.",
            "Excellent posting: specific scope, disclosed comp, coherent "
            "requirements from a clearly real team.",
        ],
    },
    # The old wording ("realistic chance of an interview") made Jev answer
    # 0.2-0.4 for nearly every posting — 1 of ~900 jobs ever reached GO.
    # Hard blockers (industry, work arrangement, clearance, …) used to be
    # TEST 1 of this question; they're now their own per-blocker questions
    # (app/skills/jev_blockers.py), so a veto can say exactly what fired.
    # This one only judges hireability. Pay and competition are
    # deliberately excluded (they're scored elsewhere / unknowable).
    "apply": {
        "type": "noul",
        "instructions": (
            "Could this candidate plausibly be hired for this role based on "
            "their skills and experience? Ignore compensation, location and "
            "how competitive the role might be — those are judged separately."
        ),
        "criteria": {
            "true": (
                "The candidate's skills and experience make them a plausible "
                "hire for this role."
            ),
            "false": (
                "The candidate's skills or experience clearly don't fit what "
                "this role needs."
            ),
        },
    },
}

APPLY_GO_DEFAULT = 0.50
APPLY_NOGO_DEFAULT = 0.30

# ---- User-tunable scoring prompts -----------------------------------------
#
# The five dimension prompts (instructions + ordered criteria) and their
# weights in the overall average are editable from Settings → Jev
# scoring. Overrides persist on the claude_config volume (same git-proof
# home as the worker settings), so "tell Jev what to prioritize" is a
# settings edit, not a code change. The candidate profile/state and the
# apply yes/no judgment are NOT exposed. A dimension's criteria list may
# be 2-10 levels (worst → best); scores rescale to 0-100 by its own
# length.

_SETTINGS_PATH = Path("/root/.claude/jsp-jev-settings.json")
MIN_CRITERIA = 2
MAX_CRITERIA = 10
MAX_WEIGHT = 5.0


def _load_settings() -> dict:
    try:
        data = json.loads(_SETTINGS_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
        return {}


def _valid_override(o: Any) -> Optional[dict]:
    """Return a cleaned {instructions, criteria} override, or None if
    unusable (falls back to the default prompt)."""
    if not isinstance(o, dict):
        return None
    instructions = str(o.get("instructions") or "").strip()[:2000]
    criteria = [
        str(c).strip()[:600]
        for c in (o.get("criteria") or [])
        if str(c).strip()
    ]
    if not instructions or not (MIN_CRITERIA <= len(criteria) <= MAX_CRITERIA):
        return None
    return {"instructions": instructions, "criteria": criteria}


def get_scoring_config() -> dict:
    """Effective per-dimension config for the API/UI: prompt text,
    criteria, weight, and whether it's overridden — plus the defaults so
    the UI can offer reset."""
    data = _load_settings()
    overrides = data.get("overrides") if isinstance(data.get("overrides"), dict) else {}
    weights = data.get("weights") if isinstance(data.get("weights"), dict) else {}
    floors = data.get("floors") if isinstance(data.get("floors"), dict) else {}
    dims = []
    for key, label in SCORE_DIMENSIONS:
        default = _QUESTIONS[key]
        ov = _valid_override(overrides.get(key))
        try:
            w = float(weights.get(key, 1.0))
        except (TypeError, ValueError):
            w = 1.0
        try:
            floor = int(floors.get(key, 0))
        except (TypeError, ValueError):
            floor = 0
        dims.append({
            "key": key,
            "label": label,
            # Minimum subscore: below it the job is NO-GO (0 = off).
            "floor": max(0, min(100, floor)),
            "instructions": (ov or default)["instructions"],
            "criteria": list((ov or default)["criteria"]),
            "weight": max(0.0, min(MAX_WEIGHT, w)),
            "overridden": ov is not None,
            "default_instructions": default["instructions"],
            "default_criteria": list(default["criteria"]),
        })
    from app.skills.jev_blockers import BLOCKERS, clean_config

    return {
        "dimensions": dims,
        "apply": _apply_config(data),
        "blockers": {**clean_config(data.get("blockers")), "definitions": BLOCKERS},
    }


def _apply_default() -> dict:
    q = _QUESTIONS["apply"]
    return {
        "instructions": q["instructions"],
        "criteria_true": q["criteria"]["true"],
        "criteria_false": q["criteria"]["false"],
        "go_threshold": APPLY_GO_DEFAULT,
        "nogo_threshold": APPLY_NOGO_DEFAULT,
    }


def _valid_apply(o: Any) -> Optional[dict]:
    """Cleaned apply-question override, or None (use the default)."""
    if not isinstance(o, dict):
        return None
    d = _apply_default()
    out = {
        "instructions": str(o.get("instructions") or "").strip()[:4000] or d["instructions"],
        "criteria_true": str(o.get("criteria_true") or "").strip()[:1000] or d["criteria_true"],
        "criteria_false": str(o.get("criteria_false") or "").strip()[:1000] or d["criteria_false"],
    }
    try:
        go = float(o.get("go_threshold", d["go_threshold"]))
        nogo = float(o.get("nogo_threshold", d["nogo_threshold"]))
    except (TypeError, ValueError):
        go, nogo = d["go_threshold"], d["nogo_threshold"]
    go, nogo = min(max(go, 0.0), 1.0), min(max(nogo, 0.0), 1.0)
    if nogo >= go:  # keep a non-empty "maybe" band
        go, nogo = d["go_threshold"], d["nogo_threshold"]
    out["go_threshold"], out["nogo_threshold"] = round(go, 3), round(nogo, 3)
    return None if out == d else out


def _apply_config(data: dict) -> dict:
    """Effective "worth applying" question + GO / NO-GO thresholds."""
    ov = _valid_apply(data.get("apply"))
    eff = ov or _apply_default()
    return {**eff, "overridden": ov is not None, "defaults": _apply_default()}


def save_scoring_config(
    overrides: dict[str, Any],
    weights: dict[str, Any],
    apply: Optional[dict] = None,
    floors: Optional[dict] = None,
    blockers: Optional[dict] = None,
) -> dict:
    """Persist prompt overrides + weights (+ the apply question, dimension
    floors and hard-blocker settings when given; None keeps what's saved). An override
    missing/invalid for a key resets that dimension to the default.
    Returns the new effective config."""
    keys = {k for k, _ in SCORE_DIMENSIONS}
    clean_ov: dict[str, dict] = {}
    for key, o in (overrides or {}).items():
        if key not in keys:
            continue
        v = _valid_override(o)
        if v is not None:
            default = _QUESTIONS[key]
            # Storing a byte-identical copy of the default is noise, not
            # an override.
            if (
                v["instructions"] != default["instructions"]
                or v["criteria"] != list(default["criteria"])
            ):
                clean_ov[key] = v
    clean_w: dict[str, float] = {}
    for key, w in (weights or {}).items():
        if key not in keys:
            continue
        try:
            wf = float(w)
        except (TypeError, ValueError):
            continue
        wf = max(0.0, min(MAX_WEIGHT, wf))
        if wf != 1.0:
            clean_w[key] = wf
    new_data: dict[str, Any] = {"overrides": clean_ov, "weights": clean_w}
    saved = _load_settings()
    if floors is None:
        floors = saved.get("floors") if isinstance(saved.get("floors"), dict) else {}
    clean_f: dict[str, int] = {}
    for key, f in (floors or {}).items():
        try:
            fi = max(0, min(100, int(f)))
        except (TypeError, ValueError):
            continue
        if key in keys and fi:
            clean_f[key] = fi
    if clean_f:
        new_data["floors"] = clean_f
    from app.skills.jev_blockers import clean_config

    bl = clean_config(blockers if blockers is not None else saved.get("blockers"))
    new_data["blockers"] = bl
    apply_ov = _valid_apply(apply) if apply is not None else _valid_apply(_load_settings().get("apply"))
    if apply_ov is not None:
        new_data["apply"] = apply_ov
    # Email-triage questions are saved separately — keep them.
    eq = _load_settings().get("email_questions")
    if isinstance(eq, dict) and eq:
        new_data["email_questions"] = eq
    try:
        _SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SETTINGS_PATH.write_text(json.dumps(new_data, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("Failed to persist Jev scoring settings: %s", exc)
    return get_scoring_config()


def _build_questions() -> tuple[dict[str, Any], dict[str, int], dict[str, float]]:
    """Merged question map for the API call, plus per-dimension level
    counts and weights."""
    cfg = get_scoring_config()
    questions: dict[str, Any] = {}
    levels: dict[str, int] = {}
    weights: dict[str, float] = {}
    for d in cfg["dimensions"]:
        questions[d["key"]] = {
            "type": "score",
            "instructions": d["instructions"],
            "criteria": d["criteria"],
        }
        levels[d["key"]] = len(d["criteria"])
        weights[d["key"]] = d["weight"]
    a = cfg["apply"]
    questions["apply"] = {
        "type": "noul",
        "instructions": a["instructions"],
        "criteria": {"true": a["criteria_true"], "false": a["criteria_false"]},
    }
    return questions, levels, weights


class JevError(RuntimeError):
    """HTTP / protocol failure from the Jev API. The message embeds the
    status code + body snippet, so the queue worker's rate-limit
    detector (which matches ' 429', 'rate limit', …) parks the task on
    quota errors instead of burning retries."""


# ---- Companion Activity feed ----------------------------------------------
#
# Every Jev round-trip shows up on the Companion Activity page as its own
# task row (source "jev"), like the LLM skills do. `activity` is
# (item_id, label); item_id should be stable per logical unit of work so a
# rescore updates the same row instead of piling up duplicates.

Activity = Optional[tuple[str, str]]


def _emit(activity: Activity, kind: str, **extra: Any) -> None:
    if not activity:
        return
    try:
        from app.skills import queue_bus

        queue_bus.publish({
            "kind": kind,
            "source": "jev",
            "item_id": activity[0],
            "label": activity[1],
            "t": datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
            **extra,
        })
    except Exception:  # the feed is cosmetic — never break a Jev call
        log.debug("jev: activity publish failed", exc_info=True)


def _finish(activity: Activity, started: float, summary: str) -> None:
    _emit(activity, "text", text=summary)
    _emit(activity, "done", duration_ms=int((time.monotonic() - started) * 1000))


async def _post(
    api_key: str,
    state: dict,
    questions: dict,
    timeout_seconds: int,
    activity: Activity = None,
) -> dict:
    """One System One round-trip; returns the `answers` map. Narrates
    start / failure to the activity feed; callers report success via
    _finish with a human summary."""
    _emit(activity, "start")
    _emit(activity, "text", text=f"Asking Jev {len(questions)} question(s)…")
    try:
        return await _post_raw(api_key, state, questions, timeout_seconds)
    except JevError as exc:
        _emit(activity, "error", text=str(exc))
        raise


# At most this many Jev calls in flight at once (queue worker + email
# triage + interactive scoring share it). A bulk rescore then queues
# here instead of piling onto Jev until requests time out.
JEV_MAX_CONCURRENT = 4  # default; the live cap is the worker's "jev" lane limit
CONNECT_TIMEOUT = 15.0
_jev_cond: Optional[asyncio.Condition] = None
_jev_inflight = 0
_jev_waiting = 0


def jev_load() -> dict[str, int]:
    return {"max": _jev_limit(), "in_flight": _jev_inflight, "waiting": _jev_waiting}


def _jev_limit() -> int:
    """Concurrent Jev calls allowed — follows the Companion Activity
    page's Jev lane setting (re-read each call)."""
    try:
        from app.skills.worker_settings import get_lane_limit

        return get_lane_limit("jev")
    except Exception:  # noqa: BLE001
        return JEV_MAX_CONCURRENT


def _transport_reason(exc: Exception, read_timeout: float) -> tuple[str, str]:
    """(what happened, likely cause) for an httpx transport failure.
    httpx timeouts stringify to "" — never rely on str(exc) alone."""
    import httpx

    name = type(exc).__name__
    detail = str(exc).strip()
    if isinstance(exc, httpx.ConnectTimeout):
        return (f"couldn't open a connection within {CONNECT_TIMEOUT:.0f}s ({name})",
                "network / DNS trouble on the server, or api.typesafe.ai unreachable")
    if isinstance(exc, httpx.ReadTimeout):
        return (f"connected, but Jev sent no answer within {read_timeout:.0f}s ({name})",
                "Jev is slow or busy right now — the request may still have been processed")
    if isinstance(exc, httpx.WriteTimeout):
        return (f"timed out sending the request ({name})", "slow or congested upstream network")
    if isinstance(exc, httpx.PoolTimeout):
        return (f"no free HTTP connection ({name})", "too many concurrent requests in this process")
    if isinstance(exc, httpx.ConnectError):
        return (f"couldn't connect ({name}: {detail or 'no detail'})",
                "DNS failure, firewall, or api.typesafe.ai down")
    if isinstance(exc, (httpx.RemoteProtocolError, httpx.ReadError)):
        return (f"the connection dropped mid-response ({name}: {detail or 'no detail'})",
                "Jev closed the connection — usually a restart or heavy load on their side")
    return (f"{name}: {detail or 'no detail'}", "unexpected network error")


async def _post_raw(api_key: str, state: dict, questions: dict, timeout_seconds: int) -> dict:
    import httpx

    global _jev_cond, _jev_inflight, _jev_waiting
    if _jev_cond is None:
        _jev_cond = asyncio.Condition()
    body = {"state": state, "model": _MODEL, "questions": questions}
    size_kb = len(json.dumps(body, default=str)) / 1024
    queued_at = time.monotonic()
    _jev_waiting += 1
    try:
        async with _jev_cond:
            while _jev_inflight >= _jev_limit():
                await _jev_cond.wait()
            _jev_inflight += 1
    finally:
        _jev_waiting -= 1
    waited = time.monotonic() - queued_at
    started = time.monotonic()
    timeout = httpx.Timeout(
        connect=CONNECT_TIMEOUT, read=float(timeout_seconds), write=30.0, pool=10.0
    )

    def ctx() -> str:
        return (
            f"[POST {_API_URL} model={_MODEL}, {len(questions)} question(s), "
            f"{size_kb:.1f} KB; failed after {time.monotonic() - started:.1f}s"
            + (f", waited {waited:.1f}s for a Jev slot" if waited >= 0.5 else "")
            + f"; {_jev_inflight} Jev call(s) in flight, {_jev_waiting} waiting]"
        )

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            try:
                resp = await client.post(
                    _API_URL,
                    json=body,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                )
            except httpx.HTTPError as exc:
                what, why = _transport_reason(exc, float(timeout_seconds))
                raise JevError(
                    f"Jev API transport error: {what}. Likely cause: {why}. Not retried "
                    f"automatically — rescore the job when ready. {ctx()}"
                ) from exc
        if resp.status_code >= 400:
            rid = resp.headers.get("x-request-id") or resp.headers.get("request-id")
            hint = (
                "rate limited — the task waits and resumes automatically"
                if resp.status_code == 429
                else "API key rejected — check Settings → API Keys → TypeSafe Jev"
                if resp.status_code in (401, 403)
                else "Jev server error"
                if resp.status_code >= 500
                else "Jev rejected the request (bad input)"
            )
            raise JevError(
                f"Jev API HTTP {resp.status_code} ({hint}): "
                f"{(resp.text or '').strip()[:800] or '(empty body)'}"
                + (f" [Jev request id {rid}]" if rid else "")
                + f" {ctx()}"
            )
        try:
            return resp.json()["answers"]
        except (KeyError, ValueError) as exc:
            raise JevError(
                f"Jev API returned an unexpected shape: {(resp.text or '')[:800]} {ctx()}"
            ) from exc
    finally:
        async with _jev_cond:
            _jev_inflight -= 1
            _jev_cond.notify_all()


# ---- Email triage ----------------------------------------------------------
#
# First rung of the email-classification ladder (Jev → LLM → human). Each
# email type is one yes/no question, so Jev returns an independent,
# calibrated probability per type; the caller accepts Jev's answer only
# when one type clearly wins, and escalates to the LLM classifier
# otherwise.

EMAIL_INTENT_QUESTIONS: dict[str, str] = {
    "rejection": "The employer is declining the candidate / not moving forward with their application.",
    "interview_invite": "The employer wants to schedule a conversation with the candidate: a recruiter call, phone screen, or interview.",
    "take_home_assigned": "The candidate is asked to complete something before talking to a person: an online assessment, coding test, take-home exercise, screening questionnaire, or one-way video interview.",
    "offer": "The employer is extending a job offer to the candidate.",
    "withdrew": "This confirms that the candidate withdrew their own application.",
    "ghosted": "The employer closed the role or the candidate's application without any interview and without a direct rejection.",
    "status_update": "A job-application status update that requires no decision: an application-received confirmation, 'still reviewing', or 'position on hold'.",
    "unrelated": "This email is not about one of the candidate's job applications at all (marketing, job alerts, newsletters, personal mail).",
}


PHONE_SCREEN_QUESTION = (
    "If this email invites the candidate to talk, is it only a first "
    "call with a recruiter / phone screen (rather than an interview "
    "with the hiring team)?"
)
EMAIL_QUESTION_LABELS = {
    "rejection": "Rejection",
    "interview_invite": "Interview / screening request",
    "take_home_assigned": "Assessment / take-home",
    "offer": "Offer",
    "withdrew": "Withdrawal confirmation",
    "ghosted": "Closed without interview",
    "status_update": "Status update",
    "unrelated": "Not job-related",
    "_phone_screen": "Phone screen vs. team interview",
}


def _email_defaults() -> dict[str, str]:
    return {**EMAIL_INTENT_QUESTIONS, "_phone_screen": PHONE_SCREEN_QUESTION}


def email_questions_effective() -> dict[str, str]:
    saved = _load_settings().get("email_questions")
    saved = saved if isinstance(saved, dict) else {}
    out = {}
    for k, default in _email_defaults().items():
        v = str(saved.get(k) or "").strip()[:2000]
        out[k] = v or default
    return out


def email_questions_view() -> list[dict]:
    eff, defaults = email_questions_effective(), _email_defaults()
    return [
        {"key": k, "label": EMAIL_QUESTION_LABELS.get(k, k), "text": eff[k],
         "default": defaults[k], "overridden": eff[k] != defaults[k]}
        for k in defaults
    ]


def save_email_questions(texts: dict[str, Any]) -> None:
    """Persist only the questions that differ from the default."""
    defaults = _email_defaults()
    clean = {
        k: str(v).strip()[:2000]
        for k, v in (texts or {}).items()
        if k in defaults and str(v or "").strip() and str(v).strip() != defaults[k]
    }
    data = _load_settings()
    if clean:
        data["email_questions"] = clean
    else:
        data.pop("email_questions", None)
    try:
        _SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _SETTINGS_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except OSError as exc:
        log.warning("Failed to persist Jev email questions: %s", exc)


async def classify_email(
    api_key: str,
    *,
    email_state: dict[str, Any],
    timeout_seconds: int = 90,
    activity: Activity = None,
) -> dict[str, float]:
    """Return {intent: probability} for every email type, plus
    "_phone_screen": probability that an interview invite is only a
    first recruiter / phone screen."""
    texts = email_questions_effective()
    questions: dict[str, Any] = {
        key: {
            "type": "noul",
            "instructions": "Does this email belong in this category? " + texts[key],
            "criteria": {
                "true": "Yes — this is the email's main purpose.",
                "false": "No — the email is about something else.",
            },
        }
        for key in EMAIL_INTENT_QUESTIONS
    }
    questions["_phone_screen"] = {
        "type": "noul",
        "instructions": texts["_phone_screen"],
        "criteria": {"true": "First recruiter call or phone screen.",
                     "false": "Team interview, or not an invitation at all."},
    }
    started = time.monotonic()
    answers = await _post(api_key, email_state, questions, timeout_seconds, activity)
    try:
        probs = {k: float(answers[k]["noul"]) for k in questions}
    except (KeyError, TypeError, ValueError) as exc:
        err = JevError(f"Jev email triage: unexpected answer shape: {answers!r}"[:500])
        _emit(activity, "error", text=str(err))
        raise err from exc
    best = max((k for k in probs if not k.startswith("_")), key=probs.get)
    _finish(
        activity, started,
        f"Most likely: {EMAIL_QUESTION_LABELS.get(best, best)} ({probs[best]:.0%})",
    )
    return probs


async def score_job_fit(
    api_key: str,
    *,
    job_state: dict[str, Any],
    timeout_seconds: int = 120,
    activity: Activity = None,
    blockers: Optional[list[dict]] = None,
) -> dict[str, Any]:
    """One evaluation round-trip covering all five dimensions plus the
    worth-applying judgment. Returns a jd_analysis-shaped dict:
    {fit_score (0-100 int — average of the dimensions),
     scores ({dimension: {score: 0-100 int, confidence: 0-1}}),
     recommendation ("go"/"maybe"/"no-go"), confidence (0-1, mean),
     apply_probability (0-1), engine ("jev")}."""
    questions, levels, weights = _build_questions()
    from app.skills.jev_blockers import clean_config

    bcfg = clean_config(_load_settings().get("blockers"))
    blockers = list(blockers or [])
    for i, b in enumerate(blockers):
        questions[f"blocker_{i}"] = {
            "type": "noul",
            "instructions": b["question"],
            "criteria": {"true": bcfg["answer_true"], "false": bcfg["answer_false"]},
        }
    started = time.monotonic()
    answers = await _post(api_key, job_state, questions, timeout_seconds, activity)

    def _to_pct(raw_score: float, n: int) -> int:
        # Jev's score is the probability-weighted level INDEX, 0..N-1 —
        # legend and probabilities are keyed "0".."N-1" (docs example: 95%
        # on level 1 + 5% on level 2 → score 1.05). Rescale to 0-100,
        # clamped defensively.
        top = float(max(n, 2) - 1)
        clamped = min(max(raw_score, 0.0), top)
        return int(round(clamped / top * 100.0))

    try:
        scores: dict[str, dict[str, float | int]] = {}
        confidences: list[float] = []
        for key, _label in SCORE_DIMENSIONS:
            ans = answers[key]
            conf = float(ans.get("confidence") or 0.0)
            scores[key] = {
                "score": _to_pct(float(ans["score"]), levels.get(key, 5)),
                "confidence": round(conf, 3),
            }
            confidences.append(conf)
        apply_p = float(answers["apply"]["noul"])
        blocker_answers = [
            {k: v for k, v in b.items() if k != "question"}
            | {"p": round(float(answers[f"blocker_{i}"]["noul"]), 3), "source": "jev"}
            for i, b in enumerate(blockers)
        ]
    except (KeyError, TypeError, ValueError) as exc:
        err = JevError(f"Jev API returned an unexpected shape: {answers!r}"[:500])
        _emit(activity, "error", text=str(err))
        raise err from exc

    # Weighted average — Settings → Jev scoring controls the weights
    # (0 drops a dimension from the headline while still reporting its
    # subscore). All-zero weights degrade to a plain average.
    total_w = sum(weights.get(k, 1.0) for k, _ in SCORE_DIMENSIONS)
    if total_w <= 0:
        fit_score = int(
            round(sum(s["score"] for s in scores.values()) / len(scores))
        )
    else:
        fit_score = int(
            round(
                sum(
                    scores[k]["score"] * weights.get(k, 1.0)
                    for k, _ in SCORE_DIMENSIONS
                )
                / total_w
            )
        )
    out = {
        "engine": "jev",
        "fit_score": fit_score,
        "scores": scores,
        "weights": {k: weights.get(k, 1.0) for k, _ in SCORE_DIMENSIONS},
        "confidence": round(sum(confidences) / len(confidences), 3),
        "apply_probability": round(apply_p, 3),
        "blockers": blocker_answers,
    }
    out.update(verdict(out))
    recommendation = out["recommendation"]
    _finish(
        activity, started,
        f"Fit {fit_score} · {recommendation.upper()} (apply {apply_p:.0%})",
    )
    return out


def verdict(analysis: dict, criteria_by_id: Optional[dict] = None) -> dict:
    """GO / MAYBE / NO-GO + veto + reasons for a Jev analysis under the
    CURRENT settings (no API call). See app/skills/jev_blockers.py."""
    from app.skills.jev_blockers import clean_config, reverdict

    data = _load_settings()
    cfg = get_scoring_config()
    return reverdict(analysis, clean_config(data.get("blockers")), cfg["dimensions"],
                     cfg["apply"], criteria_by_id)
