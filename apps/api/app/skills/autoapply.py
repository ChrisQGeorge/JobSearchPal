"""Auto-apply: a real LLM agent applying to a tracked job in a real, visible
Chrome.

How a run works
  * The agent is the Claude Code CLI on the model chosen for the
    "auto_apply" action (Settings → Models), with exactly two MCP servers:
      - `browser` — Playwright MCP inside the `browser` container, driving a
        headed Google Chrome the user watches (and can take over) live on
        the Auto Apply page via noVNC;
      - `jsp`     — this API (/api/v1/autoapply/agent-mcp, per-run token):
        application materials, stored-login typing, per-site skills, the
        answer bank, progress reports, questions to the user, submit
        approval and the final result.
    Shell / file / web-fetch tools are disallowed — the browser is its only
    way to act.
  * Secrets never reach the model: `type_credential` decrypts here and the
    browser's vault helper types the value into the focused field — and
    refuses unless that field's page is on the credential's own domain.
  * Sites are learnable — from the user: when a site gives the agent
    trouble it asks the user to step in on the live browser
    (ask_user(in_browser=true)). While it waits, the browser records what
    the user does (clicks / choices / navigations, never typed values);
    the user's explanation + those actions go back to the agent and are
    stored as an intervention. Skills are written ONLY for sites with an
    intervention — by the agent (save_site_skill refuses other sites), or
    server-side from the intervention if the agent didn't. Before acting on
    a site the agent gets its skill. Users can edit skills.
  * Anything the agent can't know it asks the user (the run pauses in
    `awaiting_user`); answers can be remembered in the answer bank.
  * Final submit needs the user's approval unless the run was started with
    auto-submit on.

One run at a time — there is one browser. The prompt is the registry key
"auto_apply" (Settings → Prompts), so it is fully user-editable.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import struct
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import or_, select, update

from app.models.autoapply import ApplyRun, ApplyRunStep, QuestionAnswer, SiteCredential, SiteSkill
from app.skills import autoapply_log as alog
from app.models.jobs import ApplicationEvent, Organization, TrackedJob

log = logging.getLogger(__name__)

BROWSER_HOST = os.environ.get("BROWSER_HOST", "browser")
BROWSER_KEY = os.environ.get("BROWSER_KEY", "")
MCP_BROWSER_URL = f"http://{BROWSER_HOST}:8931/mcp"
VAULT_URL = f"http://{BROWSER_HOST}:8932"
AGENT_MCP_URL = os.environ.get("JSP_AGENT_MCP_URL", "http://127.0.0.1:8000/api/v1/autoapply/agent-mcp")
APPLY_FILES = Path(os.environ.get("JSP_APPLY_FILES", "/apply-files"))

RUN_TIMEOUT_SECONDS = 90 * 60
ASK_TIMEOUT_SECONDS = 30 * 60
TICK_SECONDS = 5
LIVE_STATES = ("running", "awaiting_user")
# needs_human: parked — the job is at status=awaiting_human with the reason.
# not_interested: the agent found it can't / shouldn't be applied for — the
# job is at status=not_interested. failed: a system problem (browser, CLI),
# the job is left alone.
FINAL_STATES = ("submitted", "needs_human", "not_interested", "failed", "cancelled")
# A question (or "step in on the browser") never waits: the run parks the job
# at awaiting_human right away and the queue moves on. Only submit approvals
# wait live (ASK_TIMEOUT_SECONDS).
SOURCE = "auto_apply"

# Jobs in these statuses may be moved to `applied` when a run submits.
PRE_APPLY = {
    "to_review", "reviewed", "watching", "interested", "contacted_by_recruiter",
    "awaiting_human", "in_progress", "not_interested", "archived",
}

_TWO_PART_SUFFIXES = {"co", "com", "org", "net", "gov", "ac", "edu"}

AUTO_APPLY_PROMPT = """You are applying to a job for {applicant_name} in a real Google Chrome browser that they can watch live. You act ONLY through two tool sets:
  - mcp__browser__* — the browser (navigate, snapshot, click, type, select, upload files, tabs, screenshots).
  - mcp__jsp__*     — JobSearchPal: application materials, stored logins, site skills, the answer bank, progress, questions to the user, submit approval, and finishing the run.

THE JOB
{job_block}
Apply here: {apply_url}
Original posting: {posting_url}

WHEN TO MARK THE JOB "NOT INTERESTED" INSTEAD OF APPLYING
Check these first (the job description via get_profile_section("job_description"), and the posting/apply pages as you open them). If one clearly applies, stop and call mcp__jsp__finish(status="not_interested", summary=<which condition, plus the exact words on the page that show it>). Don't apply.
  - The posting is closed / no longer accepting applications / expired / removed / "this job is no longer available", or the apply page is gone for good.
  - The user's own conditions:
{not_interested_block}
Only when it's clear from what the page or description actually says — if it's ambiguous or not stated, carry on applying.
{previous_block}
FILES TO UPLOAD (absolute paths — pass them to browser_file_upload exactly)
{files_block}

WHAT YOU KNOW ABOUT THIS SITE (written after the user had to help on an earlier run — follow it)
{skills_block}

STORED LOGINS AVAILABLE
{credentials_block}

INSTRUCTIONS FROM THE USER FOR THIS RUN
{instructions_block}

HOW TO WORK
1. Call mcp__jsp__get_application_materials first: the applicant's contact details (email, phone, address, LinkedIn/GitHub/portfolio URLs), names, demographics, work authorization, preferences, standard answers, sign-up email and the files to upload. It also lists further sections — work_history, education, certifications, languages, skills, resume_text (the exact resume being uploaded), cover_letter_text, job_description — fetch them with mcp__jsp__get_profile_section(section, page) when a form needs them (e.g. a "My Experience" page needs work_history and education). mcp__jsp__search_profile(query) searches ALL of the saved data plus the answer bank in one call.
   NEVER make up information: no invented employers, titles, dates, degrees, numbers, links, references or answers. Facts must come from the materials, the answer bank, or the user. Deriving is fine when it follows directly (e.g. years of experience from work-history dates or a skill's years; "currently employed" from an open-ended job) — guessing is not.
2. Open the apply URL. Read pages with browser_snapshot (cheaper and more precise than screenshots); take a screenshot only when the layout is unclear.
3. Logins: if the site needs an account, call mcp__jsp__list_credentials with the site's host. Click the username/email field, then call mcp__jsp__type_credential(credential_id, "username"); click the password field, then type_credential(credential_id, "password"); for a one-time code use "totp_code". You never see passwords — never type one yourself and never ask the user to tell you one.
   No login for this host? If the site lets you create an account (Workday career sites on a company's own URL ask for one every time) and the materials say signup_account.available, call mcp__jsp__create_site_account(host) — it returns a credential for this exact host using the user's standard sign-up email and password. Fill the sign-up form with type_credential (email → "username"; password AND confirm-password fields → "password", clicking each field first), plus name fields from the materials, accept the required terms, and submit. If the site already has an account for that email, use "Sign in" with the same credential instead (and "Forgot password" only via ask_user). Email verification (a code or a "verify your email" link): trigger it, then call mcp__jsp__wait_for_email_code(hint=<company or site>) — it reads the user's inbox and returns the code / link; type the code, or open the link with the browser and come back. Only if it finds nothing: ask the user (in_browser=true). If no sign-up account is set up, ask the user.
4. LinkedIn "Easy Apply" or external redirects: follow the posting to wherever the real application form is.
5. Fill every field truthfully. Before asking the user anything, ALWAYS search first: mcp__jsp__search_profile with the key words (and a synonym or two — e.g. "email", "linkedin", "disability", the company name for "have you worked here before"), the relevant section via get_profile_section, and mcp__jsp__recall_answers. "Have you worked at X before?" is answered by work_history (no entry for X → No). Map the saved fact onto the form's wording and options (e.g. a saved "No" to "Will you require sponsorship?" answers "Do you need visa sponsorship now or in the future?"). Only when the answer genuinely isn't in the saved data — and the field is required — ask the user; batch several missing answers into one question when you can. Optional fields with no saved information: leave blank. Save answers the user gives you with remember_answer only if they told you to, or if they are plainly reusable facts.
6. Demographic / EEO / veteran / disability / age questions: answer from materials.demographics (map the stored value to the closest option the form offers). Where a field is missing or says "decline to answer", choose the form's "decline / prefer not to say" option. Never infer demographics from names or anything else.
7. Upload the resume (and cover letter where there's a slot) with browser_file_upload using the paths above. Paste the cover letter text into text boxes that ask for one.
   "Autofill / fill from resume" options: use them — they save time — but NEVER trust the result. Resume parsers routinely swap job titles and employers, mangle or shift dates, merge or split roles, drop jobs, invent duplicate entries, put bullet points in the wrong role, misread degrees/schools, and mangle names, phones and addresses. After the site fills the form, go through EVERY autofilled section (snapshot each page / expand each entry) and check each field against materials.resume_text and the structured materials (work_history, education, contact, names): fix wrong values, add missing entries, delete junk or duplicate entries, and clear fields that contain text that isn't in your data. Prefer the structured materials for exact dates and names; use resume_text for descriptions. Report what you corrected with report_progress (e.g. "Autofill: fixed 2 swapped titles, removed 1 duplicate role, corrected 3 dates"). If parsing made a mess that's faster to redo, delete the parsed entries and enter them manually from the materials.
8. mcp__jsp__ask_user ENDS this attempt: the job goes to the user's "awaiting human" list with your question as the reason, and a later attempt gets their resolution. So use it only when you truly can't go on — and make it count: before asking about form answers, look through the rest of the form (later pages too, where you can reach them) and put EVERY missing answer in the one question. Use it with in_browser=true when the site gives you trouble — a CAPTCHA or "verify you're human", an SMS code, or an email code wait_for_email_code couldn't find, an account you can't create or sign in to, a widget you can't operate, a page that didn't work on your one honest retry — describing exactly what's wrong and where. After it returns PARKED, stop at once.
9. {submit_policy}
10. After submitting, confirm the confirmation page/message, then call mcp__jsp__finish(status="submitted", summary, confirmation).
11. Try each thing ONCE, plus at most one honest retry — never loop. When you can't go on and asking didn't get you unstuck (or there's nobody to ask), call finish(status="needs_human", summary) where summary says exactly what a person has to do or answer so the next attempt succeeds (e.g. "Workday asks for an employee referral ID — need it or confirmation to leave blank", "hCaptcha on the sign-in page"). The job goes to the user's "awaiting human" list with that reason; their written resolution is given to the next attempt.
12. Site skills are ONLY for sites that gave you trouble. If (and only if) the user had to step in on a site — during this run, or an earlier attempt parked on a site problem the user's resolution explains — call mcp__jsp__save_site_skill for that site before finishing: turn the user's explanation and the actions they took into a concise, reusable playbook — what the problem was, how to recognise it, and exactly how to get past it next time — merged with any existing skill for the site (keep what is still true). Never include personal data, typed values, answers or credentials. Don't write skills for sites that went smoothly.
13. Use mcp__jsp__report_progress at milestones (logged in, page N of M, uploaded resume, ready to submit) so the user can follow along.
"""

SUBMIT_AFTER_APPROVAL = (
    "Before the final submit click, call mcp__jsp__request_submit_approval with a short summary of what "
    "you entered. Only click the final submit button if it returns APPROVED; if it is rejected, apply "
    "the user's note (or stop with finish(status=\"needs_human\", summary=<their note>) if they say to stop). "
    "If the approval wait times out, the reply says PARKED — stop at once."
)
SUBMIT_AUTOMATICALLY = (
    "The user turned on auto-submit for this run: once every page is complete and checked, click the "
    "final submit button yourself (no approval step)."
)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _session_factory():
    from app.core.database import BgSessionLocal

    return BgSessionLocal


# ---- Domains ---------------------------------------------------------------

def host_of(url_or_host: Optional[str]) -> str:
    s = (url_or_host or "").strip().lower()
    if "://" in s:
        try:
            s = urlparse(s).hostname or ""
        except ValueError:
            s = ""
    s = s.split("/")[0].split(":")[0]
    return s[4:] if s.startswith("www.") else s


def site_key(url_or_host: Optional[str]) -> str:
    """Skill key for a site: the registrable domain, so every Workday tenant
    (acme.wd5.myworkdayjobs.com) shares the "myworkdayjobs.com" playbook."""
    h = host_of(url_or_host)
    parts = [p for p in h.split(".") if p]
    if len(parts) <= 2:
        return h
    if len(parts[-1]) == 2 and parts[-2] in _TWO_PART_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def credential_matches(cred_domain: str, host: str) -> bool:
    d = host_of(cred_domain)
    h = host_of(host)
    return bool(d) and (h == d or h.endswith("." + d))


# ---- TOTP (RFC 6238) ---------------------------------------------------------

def totp_now(seed_b32: str, at: Optional[float] = None, step: int = 30, digits: int = 6) -> str:
    import base64

    seed = re.sub(r"[\s-]", "", seed_b32).upper()
    seed += "=" * (-len(seed) % 8)
    key = base64.b32decode(seed)
    counter = int((at if at is not None else time.time()) // step)
    mac = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (struct.unpack(">I", mac[off:off + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code).zfill(digits)


# ---- Browser container -----------------------------------------------------

class BrowserError(RuntimeError):
    pass


async def browser_call(method: str, path: str, body: Optional[dict] = None, timeout: float = 20) -> dict:
    # Logged per run (never the typed text — only which domain it was for).
    safe = {k: v for k, v in (body or {}).items() if k != "text"}
    with alog.timer() as t:
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                resp = await client.request(
                    method, f"{VAULT_URL}{path}", json=body, headers={"x-browser-key": BROWSER_KEY}
                )
        except httpx.HTTPError as exc:
            msg = (
                f"The auto-apply browser isn't reachable at {VAULT_URL} ({type(exc).__name__}: {exc}). "
                "Is the `browser` container running? (docker compose up -d browser)"
            )
            alog.event(None, "browser_error", method=method, path=path, body=safe, error=msg)
            raise BrowserError(msg) from exc
    try:
        data = resp.json()
    except ValueError:
        data = {"error": resp.text[:300]}
    if resp.status_code >= 400:
        err = str(data.get("error") or f"HTTP {resp.status_code}")
        alog.event(None, "browser_error", method=method, path=path, body=safe, status=resp.status_code, ms=t.ms, error=err)
        raise BrowserError(err)
    summary = {k: (len(v) if isinstance(v, list) else v) for k, v in data.items() if k != "tabs"}
    if "tabs" in data:
        summary["tabs"] = [x.get("url") for x in data.get("tabs") or []]
    alog.event(None, "browser_call", method=method, path=path, body=safe, status=resp.status_code, ms=t.ms, reply=summary)
    return data


# ---- Answer bank --------------------------------------------------------------

def normalize_question(q: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (q or "").lower()).strip()


def question_hash(q: str) -> str:
    return hashlib.sha1(normalize_question(q).encode("utf-8")).hexdigest()


async def remember_answer(db, user_id: int, question: str, answer: str, source: str) -> None:
    question = (question or "").strip()[:2000]
    answer = (answer or "").strip()
    if not question or not answer:
        return
    h = question_hash(question)
    row = (
        await db.execute(select(QuestionAnswer).where(QuestionAnswer.user_id == user_id, QuestionAnswer.question_hash == h))
    ).scalar_one_or_none()
    if row is None:
        db.add(QuestionAnswer(user_id=user_id, question_hash=h, question_text=question, answer=answer, source=source))
    else:
        row.answer, row.source, row.question_text = answer, source, question


async def recall_answers(db, user_id: int, query: Optional[str]) -> list[dict]:
    rows = (
        await db.execute(
            select(QuestionAnswer)
            .where(QuestionAnswer.user_id == user_id)
            .order_by(QuestionAnswer.updated_at.desc())
            .limit(500)
        )
    ).scalars().all()
    words = [w for w in normalize_question(query or "").split() if len(w) > 2]
    if words:
        scored = []
        for r in rows:
            nq = normalize_question(r.question_text)
            hits = sum(1 for w in words if w in nq)
            if hits:
                scored.append((hits, r))
        scored.sort(key=lambda x: -x[0])
        rows = [r for _, r in scored[:25]]
    else:
        rows = rows[:100]
    return [{"question": r.question_text, "answer": r.answer} for r in rows]


# ---- Materials ------------------------------------------------------------------

def _clean(v: Any) -> Any:
    from decimal import Decimal

    if isinstance(v, Decimal):
        return float(v)
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _pick(obj: Any, fields: tuple[str, ...]) -> dict:
    if obj is None:
        return {}
    out = {}
    for f in fields:
        v = getattr(obj, f, None)
        if v not in (None, "", [], {}):
            out[f] = _clean(v)
    return out


DEMOGRAPHIC_FIELDS = (
    "pronouns", "pronouns_self_describe", "gender_identity", "gender_self_describe",
    "sex_assigned_at_birth", "transgender_identification", "sexual_orientation",
    "sexual_orientation_self_describe", "race_ethnicity", "ethnicity_self_describe",
    "veteran_status", "disability_status", "accommodation_needs", "date_of_birth",
    "age_bracket", "first_generation_college_student",
)
SIGNUP_DOMAIN = "*"  # the standard sign-up account row in site_credentials


async def _demographics(db, user_id: int, demo: Any) -> dict:
    """Settings → Demographics, as the user entered it. A per-field share
    policy (if any is set) can withhold a field ("never" / "decline") or
    replace it (override_value)."""
    from app.models.preferences import DemographicSharePolicy

    out = _pick(demo, DEMOGRAPHIC_FIELDS)
    policies = (
        await db.execute(select(DemographicSharePolicy).where(DemographicSharePolicy.user_id == user_id))
    ).scalars().all()
    for pol in policies:
        name, rule = pol.field_name, (pol.policy or "").lower()
        if pol.override_value:
            out[name] = pol.override_value
        elif "never" in rule or "decline" in rule:
            out[name] = "decline to answer"
    return out


async def _history(db, user_id: int) -> dict:
    """Work history, education, certifications, languages and skills —
    what "My Experience" style pages ask for."""
    from app.models.history import Certification, Education, Language, Skill, WorkExperience

    async def rows(model, order):
        return (
            await db.execute(
                select(model).where(model.user_id == user_id, model.deleted_at.is_(None)).order_by(order)
            )
        ).scalars().all()

    org_ids = set()
    works = await rows(WorkExperience, WorkExperience.start_date.desc())
    edus = await rows(Education, Education.start_date.desc())
    certs = await rows(Certification, Certification.issued_date.desc())
    org_ids |= {w.organization_id for w in works if w.organization_id}
    org_ids |= {e.organization_id for e in edus if e.organization_id}
    org_ids |= {c.organization_id for c in certs if c.organization_id}
    orgs = dict(
        (await db.execute(select(Organization.id, Organization.name).where(Organization.id.in_(org_ids)))).all()
    ) if org_ids else {}
    skills = (
        await db.execute(
            select(Skill.name, Skill.years_experience, Skill.proficiency)
            .where(Skill.user_id == user_id, Skill.deleted_at.is_(None))
            .order_by(Skill.name)
            .limit(400)
        )
    ).all()
    return {
        "work_history": [
            {"employer": orgs.get(w.organization_id), **_pick(w, (
                "title", "start_date", "end_date", "location", "employment_type", "summary", "highlights",
                "reason_for_leaving",
            ))}
            for w in works
        ],
        "education": [
            {"school": orgs.get(e.organization_id) or getattr(e, "institution", None), **_pick(e, (
                "degree", "field_of_study", "concentration", "minor", "start_date", "end_date", "gpa", "honors",
            ))}
            for e in edus
        ],
        "certifications": [
            {"issuer_org": orgs.get(c.organization_id), **_pick(c, (
                "name", "issuer", "issued_date", "expires_date", "credential_id", "credential_url",
            ))}
            for c in certs
        ],
        "languages": [_pick(lang, ("name", "proficiency")) for lang in await rows(Language, Language.name)],
        "skills": [
            {k: v for k, v in (("name", n), ("years", _clean(y)), ("level", p)) if v not in (None, "")}
            for n, y, p in skills
        ],
    }


async def signup_identity(db, user_id: int) -> Optional[SiteCredential]:
    return (
        await db.execute(
            select(SiteCredential).where(
                SiteCredential.user_id == user_id,
                SiteCredential.domain == SIGNUP_DOMAIN,
                SiteCredential.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def build_materials(db, user_id: int, job: TrackedJob, files: dict[str, str]) -> dict:
    """Everything the agent may put in forms: contact, names, demographics
    (Settings → Demographics), work authorization, preferences, history,
    saved standard answers, the cover letter. Visa dates are left out. The
    agent must only use facts from here, the answer bank or the user."""
    from app.models.outbox import OutboxConfig
    from app.models.preferences import Demographics, JobPreferences, ResumeProfile, WorkAuthorization
    from app.skills.outbox import latest_docs

    async def one(model):
        return (
            await db.execute(select(model).where(model.user_id == user_id, model.deleted_at.is_(None)))
        ).scalars().first()

    profile = await one(ResumeProfile)
    auth = await one(WorkAuthorization)
    prefs = await one(JobPreferences)
    demo = await one(Demographics)
    company = None
    if job.organization_id:
        company = (
            await db.execute(select(Organization.name).where(Organization.id == job.organization_id))
        ).scalar_one_or_none()
    docs = await latest_docs(db, user_id, [job.id])
    cover = docs.get((job.id, "cover_letter"))
    resume = docs.get((job.id, "resume"))
    applicant = {}
    cfg = await db.get(OutboxConfig, user_id)
    if cfg is not None and isinstance((cfg.config or {}).get("applicant"), dict):
        applicant = {k: v for k, v in cfg.config["applicant"].items() if k != "schema_version"}
    return {
        "job": {
            "title": job.title,
            "company": company,
            "location": job.location,
            "workplace": job.remote_policy,
            "posting_url": job.source_url,
            "description": (job.job_description or "")[:100_000] or None,  # paged by get_profile_section
        },
        "contact": _pick(profile, (
            "full_name", "headline", "email", "phone", "location", "linkedin_url",
            "github_url", "portfolio_url", "website_url", "other_links",
        )),
        "names": _pick(demo, ("preferred_name", "legal_first_name", "legal_middle_name", "legal_last_name", "legal_suffix")),
        "demographics": await _demographics(db, user_id, demo),
        "work_authorization": _pick(auth, (
            "current_country", "current_location_city", "current_location_region", "citizenship_countries",
            "work_authorization_status", "visa_type", "visa_sponsorship_required_now",
            "visa_sponsorship_required_future", "relocation_countries_acceptable",
            "security_clearance_level", "security_clearance_active",
        )),
        "preferences": _pick(prefs, (
            "salary_currency", "salary_preferred_target", "salary_acceptable_min",
            "willing_to_relocate", "relocation_notes", "preferred_locations",
        )),
        "standard_answers": applicant,
        **(await _history(db, user_id)),
        "signup_account": (
            {"email": signup.username, "available": True}
            if (signup := await signup_identity(db, user_id)) and signup.username and signup.encrypted_password
            else {"available": False}
        ),
        "files": files,
        # The exact text of the resume being uploaded — the ground truth for
        # checking anything a site's "autofill from resume" put in the form.
        "resume_text": (resume.content_md if resume else None),
        "cover_letter_text": (cover.content_md if cover else None),
    }


# ---- Serving materials to the agent in readable pieces ------------------------------
# Claude Code spills a large MCP tool result to a file (showing only the first
# couple of KB) — and the agent has no file tools. A full profile is 50 KB+,
# so the agent saw only the start of the job description. Materials are
# therefore served as a small core, plus named sections paged to a safe size,
# plus a search across everything.

CORE_KEYS = (
    "contact", "names", "demographics", "work_authorization", "preferences",
    "standard_answers", "signup_account", "files",
)
SECTION_KEYS = (
    "work_history", "education", "certifications", "languages", "skills",
    "resume_text", "cover_letter_text", "job_description",
)
PAGE_CHARS = 8000


def _section_value(m: dict, key: str) -> Any:
    if key == "job_description":
        return (m.get("job") or {}).get("description")
    return m.get(key)


def core_materials(m: dict, apply_url: Optional[str]) -> dict:
    core = {k: m.get(k) for k in CORE_KEYS}
    core["job"] = {k: v for k, v in (m.get("job") or {}).items() if k != "description"}
    core["apply_url"] = apply_url
    more = {}
    for k in SECTION_KEYS:
        v = _section_value(m, k)
        if isinstance(v, str):
            more[k] = f"{len(v)} chars" if v else "empty"
        elif isinstance(v, list):
            more[k] = f"{len(v)} entries" if v else "empty"
        else:
            more[k] = "empty"
    core["more_sections"] = more
    core["how_to_get_more"] = (
        "get_profile_section(section, page) returns any section above (long ones are paged); "
        "search_profile(query) searches ALL of this data plus the answer bank."
    )
    return core


def _pages(value: Any) -> list[Any]:
    """Split a section into pages that each stay well under the tool-output cap."""
    if isinstance(value, str):
        return [value[i:i + PAGE_CHARS] for i in range(0, len(value), PAGE_CHARS)] or [""]
    if isinstance(value, list):
        pages, cur, size = [], [], 0
        for item in value:
            n = len(json.dumps(item, default=str))
            if cur and size + n > PAGE_CHARS:
                pages.append(cur)
                cur, size = [], 0
            cur.append(item)
            size += n
        pages.append(cur)
        return pages
    return [value]


def profile_section(m: dict, key: str, page: int = 1) -> dict:
    if key not in SECTION_KEYS and key not in CORE_KEYS:
        return {"error": f"Unknown section {key!r}. Sections: {', '.join(SECTION_KEYS + CORE_KEYS)}"}
    value = _section_value(m, key)
    if value in (None, "", [], {}):
        return {"section": key, "empty": True}
    pages = _pages(value)
    page = max(1, min(int(page or 1), len(pages)))
    out = {"section": key, "page": page, "pages": len(pages)}
    out["text" if isinstance(value, str) else "items"] = pages[page - 1]
    if page < len(pages):
        out["next"] = f"get_profile_section({key!r}, {page + 1})"
    return out


def _flatten(obj: Any, path: str = "") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out += _flatten(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            out += _flatten(v, f"{path}[{i}]")
    elif obj not in (None, ""):
        text = str(obj)
        if len(text) > 300:  # long text: search it line by line
            for n, line in enumerate(text.splitlines()):
                if line.strip():
                    out.append((f"{path} line {n + 1}", line.strip()))
        else:
            out.append((path, text))
    return out


def search_materials(m: dict, answers: list[dict], query: str, limit: int = 40) -> list[dict]:
    """Every saved fact whose path or value matches the query words, best first."""
    phrase = " ".join((query or "").lower().split())
    words = [w for w in re.findall(r"[a-z0-9@.+]+", phrase) if len(w) > 1 or w.isdigit()]
    if not words:
        return []
    data = dict(m)
    # Question and answer as ONE entry, so a hit on the question carries its answer.
    data["answer_bank"] = [f"Q: {x.get('question')} -> A: {x.get('answer')}" for x in answers]
    scored = []
    for path, value in _flatten(data):
        hay = f"{path} {value}".lower()
        hits = sum(1 for w in words if w in hay)
        if phrase in hay:
            hits += len(words) + 1  # the whole query as a phrase ranks first
        if hits:
            scored.append((hits, path, value))
    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return [{"where": p, "value": v[:500]} for _, p, v in scored[:limit]]


async def stage_files(db, user_id: int, job: TrackedJob, run_id: int) -> dict[str, str]:
    """Render the job's newest resume / cover letter to PDFs in the volume the
    browser container shares, so browser_file_upload can attach them."""
    from app.api.v1.documents import _fn_token
    from app.models.preferences import ResumeProfile
    from app.skills.outbox import latest_docs, render_pdf

    docs = await latest_docs(db, user_id, [job.id])
    name = (
        await db.execute(select(ResumeProfile.full_name).where(ResumeProfile.user_id == user_id))
    ).scalars().first()
    base = _fn_token(name) or "Applicant"
    out_dir = APPLY_FILES / f"run-{run_id}"
    out_dir.mkdir(parents=True, exist_ok=True)
    files: dict[str, str] = {}
    for doc_type, label in (("resume", "Resume"), ("cover_letter", "Cover-Letter")):
        d = docs.get((job.id, doc_type))
        if d is None:
            continue
        pdf = await render_pdf(d.title or label, d.content_md)
        path = out_dir / f"{base}_{label}.pdf"
        await asyncio.to_thread(path.write_bytes, pdf)
        os.chmod(path, 0o644)
        files[doc_type] = str(path)
    return files


# ---- Per-user auto-apply settings (User.preferences["auto_apply"]) -------------------

def _clean_settings(raw: Any) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {"not_interested_conditions": str(raw.get("not_interested_conditions") or "")[:8000]}


async def get_settings(db, user_id: int) -> dict:
    from app.models.user import User

    u = await db.get(User, user_id)
    return _clean_settings(((u.preferences if u else None) or {}).get("auto_apply"))


async def save_settings(db, user_id: int, values: dict) -> dict:
    from sqlalchemy.orm.attributes import flag_modified
    from app.models.user import User

    u = await db.get(User, user_id)
    prefs = dict(u.preferences or {})
    cur = _clean_settings(prefs.get("auto_apply"))
    cur.update({k: v for k, v in values.items() if v is not None and k in cur})
    prefs["auto_apply"] = _clean_settings(cur)
    u.preferences = prefs
    flag_modified(u, "preferences")
    await db.commit()
    return prefs["auto_apply"]


# ---- Outcomes on the job ---------------------------------------------------------------


async def settle_job(db, run: ApplyRun, outcome: str, reason: str) -> None:
    """Record a run's non-submit outcome on its job: needs_human → status
    awaiting_human with the reason (the existing awaiting-human system: job
    page box, /jobs/human-help, the MCP tools); not_interested → status
    not_interested. Jobs already past applying are left as they are."""
    job = await db.get(TrackedJob, run.tracked_job_id)
    if job is None:
        return
    reason = (reason or "").strip() or "(no reason given)"
    prev = job.status
    job._status_source = "auto_apply"  # type: ignore[attr-defined]
    if outcome == "needs_human":
        # Workflow step 7: the auditor looks for the answer in saved data.
        from app.skills.workflow import kick

        kick(run.user_id, "audit")
    if outcome == "needs_human":
        job.awaiting_human_reason = f"Auto-apply run #{run.id}: {reason}"[:8000]
        job.awaiting_human_resolution = None
        if prev in PRE_APPLY:
            job.status = "awaiting_human"
        text = f"Auto-apply needs a person: {reason}"
    elif outcome == "not_interested":
        if prev in PRE_APPLY:
            job.status = "not_interested"
        text = f"Auto-apply marked this not interested: {reason}"
    else:
        return
    db.add(ApplicationEvent(
        tracked_job_id=job.id,
        event_type="status_change" if prev != job.status else "note",
        event_date=now_utc(),
        details_md=text + (f" — moved from `{prev}` to `{job.status}`" if prev != job.status else ""),
    ))


# Runs the server ended itself (parked after an unanswered wait): the stream
# loop stops for these just like for a cancel.
_STOPPED: set[int] = set()


async def park_run(run_id: int, reason: str, park: Optional[dict] = None) -> None:
    async with _session_factory()() as db:
        run = await db.get(ApplyRun, run_id)
        if run is None or run.state in FINAL_STATES:
            return
        run.state, run.finished_at = "needs_human", now_utc()
        run.pending_question = None
        run.error_message = reason[:4000]
        res = dict(run.result or {})
        res.pop("awaiting", None)
        res.pop("in_browser", None)
        res["summary"] = reason[:4000]
        if park:
            res["park"] = park
        run.result = res
        await settle_job(db, run, "needs_human", reason)
        await db.commit()
    _STOPPED.add(run_id)
    alog.event(run_id, "parked", reason=reason)
    await add_step(run_id, "finish", {"status": "needs_human", "summary": reason})


async def _seed_from_parked(db, run: ApplyRun, job: TrackedJob) -> dict:
    """A new attempt after the user resolved a run parked on a *site*
    problem (ask_user in_browser): that problem plus the user's resolution
    count as an intervention on the site, so a skill gets written from it
    (by the agent, or server-side after the run)."""
    resolution = (job.awaiting_human_resolution or "").strip()
    if not resolution:
        return {}
    prev = (
        await db.execute(
            select(ApplyRun)
            .where(ApplyRun.tracked_job_id == job.id, ApplyRun.id < run.id, ApplyRun.state == "needs_human")
            .order_by(ApplyRun.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    park = ((prev.result if prev else None) or {}).get("park") or {}
    if not (park.get("in_browser") and park.get("domain")):
        return {}
    return {"interventions": [{
        "domain": park["domain"],
        "problem": (prev.error_message or "")[:2000],
        "user_note": resolution[:4000],
        "actions": [],
        "at": now_utc().isoformat(timespec="seconds"),
        "from_run": prev.id,
    }]}


async def build_prompt(db, run: ApplyRun, job: TrackedJob, materials: dict) -> str:
    from app.skills.prompt_registry import render_prompt

    url = run.apply_url or job.source_url or ""
    keys = {site_key(url)} if url else set()
    skills = []
    if keys:
        rows = (
            await db.execute(select(SiteSkill).where(SiteSkill.user_id == run.user_id, SiteSkill.domain.in_(keys)))
        ).scalars().all()
        for s in rows:
            s.runs_used = (s.runs_used or 0) + 1
            skills.append(f"--- {s.domain} ---\n{s.content_md.strip()}")
    creds = (
        await db.execute(
            select(SiteCredential).where(
                SiteCredential.user_id == run.user_id,
                SiteCredential.deleted_at.is_(None),
                SiteCredential.domain != SIGNUP_DOMAIN,
            )
        )
    ).scalars().all()
    job_info = materials["job"]
    files = materials["files"]
    settings = await get_settings(db, run.user_id)
    conditions = [ln.strip() for ln in (settings["not_interested_conditions"] or "").splitlines() if ln.strip()]
    previous = ""
    if (job.awaiting_human_reason or "").strip() or (job.awaiting_human_resolution or "").strip():
        previous = (
            "\nAN EARLIER ATTEMPT NEEDED A PERSON — use their resolution\n"
            f"  What was needed: {(job.awaiting_human_reason or '(not recorded)').strip()}\n"
            f"  The user's resolution: {(job.awaiting_human_resolution or '(none written — ask if it still blocks you)').strip()}\n"
        )
    return render_prompt("auto_apply", dict(
        applicant_name=(materials["contact"].get("full_name") or "the applicant"),
        job_block="\n".join(
            f"  {k}: {v}" for k, v in (
                ("Title", job_info["title"]), ("Company", job_info["company"]),
                ("Location", job_info["location"]), ("Workplace", job_info["workplace"]),
            ) if v
        ),
        apply_url=url or "(none — find the posting from the job details)",
        posting_url=job.source_url or "(none)",
        not_interested_block="\n".join(f"      - {c}" for c in conditions) or "      (none set)",
        previous_block=previous,
        files_block="\n".join(f"  {k}: {v}" for k, v in files.items()) or "  (no documents generated for this job)",
        skills_block="\n\n".join(skills) or "  (nothing yet — you'll write the first skill for this site)",
        credentials_block="\n".join(
            f"  #{c.id} {c.domain} — {c.label}" + (f" (user: {c.username})" if c.username else "")
            for c in creds
        ) or "  (none stored)",
        instructions_block=(run.instructions or "").strip() or "  (none)",
        submit_policy=SUBMIT_AUTOMATICALLY if run.auto_submit else SUBMIT_AFTER_APPROVAL,
    )).text


# ---- Steps / bus -------------------------------------------------------------------

def _emit(run_id: int, label: str, ev: dict) -> None:
    from app.skills.queue_bus import publish

    ev = alog.scrub(run_id, ev)
    publish({**ev, "source": SOURCE, "item_id": f"apply:{run_id}", "label": label,
             "t": now_utc().isoformat(timespec="seconds")})


async def add_step(run_id: int, kind: str, payload: dict) -> None:
    # Steps are shown on the page: never let a typed secret through (a page
    # snapshot / tool error can echo a field's value back).
    payload = alog.scrub(run_id, payload)
    async with _session_factory()() as db:
        db.add(ApplyRunStep(run_id=run_id, kind=kind, payload=payload))
        await db.commit()


# ---- Pausing for the user ---------------------------------------------------------

_CANCELLED: set[int] = set()


def summarize_actions(events: list[dict], limit: int = 80) -> list[str]:
    """Recorded browser events → readable lines ("chose 'United States' in
    'Country'"). Typed values are never recorded, only that a field was
    filled."""
    lines: list[str] = []
    for ev in events or []:
        el = ev.get("el") or {}
        what = el.get("label") or el.get("text") or el.get("id") or el.get("role") or el.get("tag") or "element"
        kind = el.get("role") or el.get("tag") or "element"
        t = ev.get("type")
        if t == "navigate":
            u = urlparse(str(ev.get("url") or ""))
            if u.scheme in ("http", "https"):
                line = f"went to {u.netloc}{u.path[:80]}"
            else:
                continue
        elif t == "click":
            line = f"clicked {kind} '{what}'"
        elif t == "change":
            if "chosen" in el:
                line = f"chose '{el.get('chosen')}' in '{what}'"
            elif "checked" in el:
                line = f"{'checked' if el.get('checked') else 'unchecked'} '{what}'"
            elif "files" in el:
                line = f"attached {el.get('files')} file(s) in '{what}'"
            else:
                line = f"filled in '{what}'"
        elif t == "submit":
            line = f"submitted the form ('{what}')"
        else:
            continue
        if not lines or lines[-1] != line:
            lines.append(line)
    return lines[:limit]


def _intervention_domain(events: list[dict], fallback_url: Optional[str]) -> Optional[str]:
    counts: dict[str, int] = {}
    for ev in events or []:
        u = ev.get("url")
        if isinstance(u, str) and u.startswith("http"):
            k = site_key(u)
            counts[k] = counts.get(k, 0) + 1
    if counts:
        return max(counts.items(), key=lambda kv: kv[1])[0]
    if fallback_url and str(fallback_url).startswith("http"):
        return site_key(fallback_url)
    return None


async def park_for_question(run_id: int, question: str, label: str, in_browser: bool = False) -> str:
    """ask_user: no waiting, no retry — the job goes straight to
    awaiting_human with the question as the reason, and the queue moves on.
    Where it happened is kept so the next attempt (after the user writes a
    resolution) can turn a site problem into a site skill."""
    url = None
    try:
        url = (await browser_call("POST", "/record/start")).get("url")
        await browser_call("POST", "/record/stop")
    except BrowserError as exc:
        alog.event(run_id, "error", where="park_for_question", error=str(exc))
    alog.event(run_id, "ask_parks", in_browser=bool(in_browser), question=question, url=url)
    await add_step(run_id, "ask_user", {"question": question, "kind": "question", "in_browser": bool(in_browser)})
    _emit(run_id, label, {"kind": "text", "text": f"Handed to you (awaiting human): {question[:300]}"})
    await park_run(run_id, question, {"in_browser": bool(in_browser), "domain": site_key(url) if url else None})
    return (
        "PARKED: the job was handed to the user (awaiting human) with your question as the reason; the next "
        "attempt gets their resolution. Stop now — make no more tool calls."
    )


async def wait_for_user(
    run_id: int, question: str, kind: str, label: str, in_browser: bool = False
) -> str:
    """Park the run in awaiting_user with `question` and block until the user
    answers (or cancels / the wait times out). While waiting, record what the
    user does in the browser; an answered question with browser actions (or
    one flagged in_browser) is stored as an *intervention* on that site —
    the only thing site skills are written from. Returns the tool reply."""
    async with _session_factory()() as db:
        run = await db.get(ApplyRun, run_id)
        run.state = "awaiting_user"
        run.pending_question = question[:4000]
        run.pending_question_hash = question_hash(question)
        run.user_answer = None
        res = dict(run.result or {})
        res["awaiting"] = kind
        res["in_browser"] = bool(in_browser)
        run.result = res
        await db.commit()
    start_url = None
    alog.event(run_id, "wait_for_user", ask_kind=kind, in_browser=bool(in_browser), question=question)
    try:
        start_url = (await browser_call("POST", "/record/start")).get("url")
    except BrowserError as exc:
        alog.event(run_id, "error", where="record/start", error=str(exc))
    await add_step(run_id, "ask_user", {"question": question, "kind": kind, "in_browser": bool(in_browser)})
    _emit(run_id, label, {"kind": "text", "text": f"Waiting for you: {question[:300]}"})

    async def stop_recording() -> list[dict]:
        try:
            return list((await browser_call("POST", "/record/stop")).get("events") or [])
        except BrowserError:
            return []

    wait_s = ASK_TIMEOUT_SECONDS
    deadline = time.monotonic() + wait_s
    while True:
        await asyncio.sleep(2)
        async with _session_factory()() as db:
            run = await db.get(ApplyRun, run_id)
            cancelled = run is None or run.state == "cancelled" or run_id in _CANCELLED
            answer = None if cancelled else run.user_answer
        if cancelled:
            await stop_recording()
            alog.event(run_id, "wait_cancelled", ask_kind=kind)
            return "The user cancelled this run. Stop immediately — make no more browser actions."
        if answer is None:
            if time.monotonic() >= deadline:
                break
            continue
        events = await stop_recording()
        actions = summarize_actions(events)
        alog.event(run_id, "user_answered", ask_kind=kind, answer=answer, recorded_events=len(events),
                   actions=actions, raw_events=events[:100])
        intervention = None
        if kind == "question" and (actions or in_browser):
            intervention = {
                "domain": _intervention_domain(events, start_url),
                "problem": question[:2000],
                "user_note": answer[:4000],
                "actions": actions,
                "at": now_utc().isoformat(timespec="seconds"),
            }
        async with _session_factory()() as db:
            run = await db.get(ApplyRun, run_id)
            run.state = "running"
            run.pending_question = None
            res = dict(run.result or {})
            res.pop("awaiting", None)
            res.pop("in_browser", None)
            if kind == "approval":
                res["approved"] = answer.startswith("APPROVED")
            if intervention:
                res["interventions"] = [*res.get("interventions", []), intervention]
            run.result = res
            await db.commit()
        await add_step(run_id, "answer", {"answer": answer[:4000], "kind": kind})
        if intervention:
            await add_step(run_id, "intervention", {"domain": intervention["domain"], "actions": actions})
        reply = answer
        if actions:
            reply += (
                "\n\nWhat the user did in the browser while you waited (typed values are never recorded):\n- "
                + "\n- ".join(actions)
                + "\n\nThe page may have changed — take a fresh snapshot before continuing."
            )
        if intervention and intervention["domain"]:
            reply += (
                f"\n\nThe user had to step in on {intervention['domain']}: before you finish, call "
                f"save_site_skill for {intervention['domain']} so this goes smoothly next time."
            )
        return reply
    # Nobody answered in time: hand the job to the user for later (status
    # awaiting_human with the question as the reason) and let the queue move on.
    await stop_recording()
    alog.event(run_id, "wait_timeout", ask_kind=kind, waited_s=wait_s)
    if kind == "approval":
        reason = ("Ready to submit, but nobody approved it in time. What the agent had entered:\n"
                  + question.split("\n\n", 1)[-1])
    else:
        reason = question
    await park_run(run_id, reason)
    return (
        "PARKED: the user isn't available. The job was handed to them with your question as the reason; "
        "the next attempt gets their resolution. Stop now — make no more tool calls."
    )


SKILL_FROM_INTERVENTION_PROMPT = """You maintain short, reusable playbooks that help a browser agent apply to jobs on one website.

During an application on {domain}, the agent got stuck and the user stepped in.

What the agent said the problem was:
{problem}

What the user said (their explanation of the problem / what they did):
{user_note}

What the user did in the browser (recorded; typed values are not recorded):
{actions}

Existing playbook for {domain} (may be empty):
{existing}

Write the updated playbook in markdown, at most ~40 lines: what the problem looks like (how to recognise it), and exactly how to get past it next time, as concrete steps. Merge with the existing playbook — keep what is still true, replace what this contradicts. Generic site behaviour only: no personal data, names, typed values, answers or credentials. Output ONLY the playbook markdown.
"""


async def write_skill_from_intervention(user_id: int, intervention: dict) -> Optional[str]:
    """Server-side skill writer, used when the agent didn't write the skill
    for a site the user had to help on. Returns the domain written, or None."""
    from app.skills.prompt_registry import render_prompt
    from app.skills.runner import run_claude_prompt

    domain = intervention.get("domain")
    if not domain:
        return None
    async with _session_factory()() as db:
        s = (
            await db.execute(select(SiteSkill).where(SiteSkill.user_id == user_id, SiteSkill.domain == domain))
        ).scalar_one_or_none()
        existing = s.content_md if s else ""
    prompt = render_prompt("auto_apply_skill", dict(
        domain=domain,
        problem=intervention.get("problem") or "(not stated)",
        user_note=intervention.get("user_note") or "(nothing)",
        actions="\n".join(f"- {a}" for a in intervention.get("actions") or []) or "(no browser actions recorded)",
        existing=existing or "(none)",
    )).text
    try:
        out = await run_claude_prompt(prompt, action="auto_apply", timeout_seconds=180, output_format="json")
    except Exception as exc:
        alog.event(None, "error", where="write_skill_from_intervention", domain=domain, error=f"{type(exc).__name__}: {exc}")
        return None
    content = (out.result or "").strip()
    alog.event(None, "skill_written", domain=domain, by="server", chars=len(content), content=content)
    if not content:
        return None
    async with _session_factory()() as db:
        s = (
            await db.execute(select(SiteSkill).where(SiteSkill.user_id == user_id, SiteSkill.domain == domain))
        ).scalar_one_or_none()
        if s is None:
            db.add(SiteSkill(user_id=user_id, domain=domain, content_md=content[:30_000], updated_by="agent", runs_used=0))
        else:
            s.content_md, s.updated_by = content[:30_000], "agent"
        await db.commit()
    return domain


# ---- Finishing --------------------------------------------------------------------

async def finish_run(run_id: int, status: str, summary: str, confirmation: Optional[str]) -> str:
    alog.event(run_id, "finish_called", status=status, summary=summary, confirmation=confirmation)
    async with _session_factory()() as db:
        run = await db.get(ApplyRun, run_id)
        if run is None:
            return "Unknown run."
        if status == "submitted" and not (run.auto_submit or (run.result or {}).get("approved")):
            return (
                "Not recorded: the user hasn't approved submitting. Call request_submit_approval first "
                "(or finish with status=\"needs_human\" if you didn't submit)."
            )
        if status == "failed":  # older wording: anything short of a submit needs the user
            status = "needs_human"
        run.state = status
        run.finished_at = now_utc()
        run.pending_question = None
        res = dict(run.result or {})
        res.update(summary=(summary or "")[:4000], confirmation=(confirmation or "")[:500] or None)
        run.result = res
        if status != "submitted":
            run.error_message = (summary or "")[:4000]
            await settle_job(db, run, status, summary)
        job = await db.get(TrackedJob, run.tracked_job_id)
        if status == "submitted" and job is not None:
            prev = job.status
            if prev in PRE_APPLY:
                job._status_source = "auto_apply"  # type: ignore[attr-defined]
                job.status = "applied"
                if job.date_applied is None:
                    job.date_applied = now_utc().date()
            db.add(ApplicationEvent(
                tracked_job_id=job.id,
                event_type="status_change" if prev != job.status else "note",
                event_date=now_utc(),
                details_md=" — ".join(filter(None, [
                    "Applied by the auto-apply agent",
                    f"moved from `{prev}` to `{job.status}`" if prev != job.status else None,
                    f"confirmation: {confirmation}" if confirmation else None,
                ])),
            ))
        await db.commit()
    await add_step(run_id, "finish", {"status": status, "summary": summary, "confirmation": confirmation})
    return f"Recorded: {status}. You're done — stop now."


# ---- The run itself ---------------------------------------------------------------

# Also no arbitrary-code tool in the browser container: the agent acts
# through page interactions only.
_DISALLOWED = (
    "Bash,Write,Edit,MultiEdit,NotebookEdit,Read,Glob,Grep,LS,WebFetch,WebSearch,Task,TodoWrite,"
    "mcp__browser__browser_run_code_unsafe"
)
# Tool results above this get spilled to a file the agent can't read; our
# tools page their data well below it, browser snapshots get headroom.
MAX_MCP_OUTPUT_TOKENS = 40000


def _compact(inp: dict) -> dict:
    return {
        k: (str(v)[:300] + "…") if isinstance(v, str) and len(str(v)) > 300 else v
        for k, v in (inp or {}).items()
    }


async def execute(run_id: int) -> None:
    from app.skills.model_settings import get_model_for
    from app.skills.runner import stream_claude_prompt

    Session = _session_factory()
    token = secrets.token_urlsafe(32)
    alog.RUN_ID.set(run_id)
    async with Session() as db:
        run = await db.get(ApplyRun, run_id)
        if run is None or run.state != "queued":
            return
        job = await db.get(TrackedJob, run.tracked_job_id)
        if job is None:
            run.state, run.error_message, run.finished_at = "failed", "The job was deleted.", now_utc()
            await db.commit()
            return
        run.state, run.started_at = "running", now_utc()
        run.model = get_model_for("auto_apply") or None
        run.agent_token_hash = hashlib.sha256(token.encode()).hexdigest()
        run.result = await _seed_from_parked(db, run, job)
        await db.commit()
        label = f"Auto-apply: {job.title}"[:200]
        try:
            files = await stage_files(db, run.user_id, job, run_id)
            materials = await build_materials(db, run.user_id, job, files)
            prompt = await build_prompt(db, run, job, materials)
            await db.commit()
        except Exception as exc:
            log.exception("auto-apply %d: preparing the run failed", run_id)
            alog.event(run_id, "error", where="prepare", error=f"{type(exc).__name__}: {exc}")
            run.state, run.finished_at = "failed", now_utc()
            run.error_message = f"Preparing the run failed: {type(exc).__name__}: {exc}"[:4000]
            run.agent_token_hash = None
            await db.commit()
            return

    alog.event(
        run_id, "run_start",
        job_id=run.tracked_job_id, job=label, model=run.model or "(CLI default)", apply_url=run.apply_url,
        auto_submit=bool(run.auto_submit), instructions=run.instructions, files=files,
        materials_sections={k: (len(v) if isinstance(v, (list, dict)) else bool(v)) for k, v in materials.items()},
        prompt_chars=len(prompt), mcp_browser=MCP_BROWSER_URL, mcp_jsp=AGENT_MCP_URL,
    )
    alog.event(run_id, "prompt", text=prompt[:60_000])
    _emit(run_id, label, {"kind": "start"})
    try:
        await browser_call("POST", "/reset")
    except BrowserError as exc:
        await _fail(run_id, str(exc))
        _emit(run_id, label, {"kind": "error", "text": str(exc)})
        return

    cfg_path = Path(tempfile.gettempdir()) / f"jsp-autoapply-{run_id}.json"
    cfg_path.write_text(json.dumps({"mcpServers": {
        "browser": {"type": "http", "url": MCP_BROWSER_URL},
        "jsp": {"type": "http", "url": AGENT_MCP_URL, "headers": {"Authorization": f"Bearer {token}"}},
    }}), "utf-8")
    os.chmod(cfg_path, 0o600)
    work_dir = Path(tempfile.gettempdir()) / f"jsp-autoapply-{run_id}"
    work_dir.mkdir(exist_ok=True)

    cost = None
    last_error = None
    tool_names: dict[str, str] = {}
    try:
        async for ev in stream_claude_prompt(
            prompt,
            action="auto_apply",
            allowed_tools=["mcp__browser", "mcp__jsp"],
            extra_args=["--mcp-config", str(cfg_path), "--strict-mcp-config", "--disallowedTools", _DISALLOWED],
            extra_env={
                "MCP_TOOL_TIMEOUT": str((ASK_TIMEOUT_SECONDS + 120) * 1000),
                "MCP_TIMEOUT": "60000",
                "MAX_MCP_OUTPUT_TOKENS": str(MAX_MCP_OUTPUT_TOKENS),
            },
            timeout_seconds=RUN_TIMEOUT_SECONDS,
            cwd=str(work_dir),
        ):
            if run_id in _CANCELLED:
                alog.event(run_id, "cancelled", where="stream")
                break
            if run_id in _STOPPED:
                # Parked by the server: don't let the agent keep driving the
                # browser after its outcome is recorded.
                alog.event(run_id, "stopped", where="stream")
                break
            t = ev.get("type")
            if t == "system" and ev.get("subtype") == "init":
                servers = ev.get("mcp_servers") or []
                alog.event(run_id, "mcp_servers", servers=servers, model=ev.get("model"),
                           tools=[x for x in (ev.get("tools") or []) if str(x).startswith("mcp__")])
                bad = [s_ for s_ in servers if isinstance(s_, dict) and s_.get("status") not in ("connected", None)]
                if bad:
                    msg = "MCP server(s) didn't connect: " + ", ".join(f"{b.get('name')} ({b.get('status')})" for b in bad)
                    await add_step(run_id, "error", {"text": msg})
                    _emit(run_id, label, {"kind": "error", "text": msg})
            elif t == "user":
                # Tool results — what the browser / jsp tools actually returned.
                for block in (ev.get("message") or {}).get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_result":
                        continue
                    content = block.get("content")
                    if isinstance(content, list):
                        text = "\n".join(
                            c.get("text", "") if c.get("type") == "text" else f"[{c.get('type')}]"
                            for c in content if isinstance(c, dict)
                        )
                    else:
                        text = str(content or "")
                    name = tool_names.get(block.get("tool_use_id") or "", "?")
                    is_err = bool(block.get("is_error"))
                    alog.event(run_id, "tool_error" if is_err else "tool_result", tool=name, text=text)
                    if is_err:
                        await add_step(run_id, "error", {"text": f"{name}: {text[:500]}"})
            elif t == "assistant":
                for block in (ev.get("message") or {}).get("content") or []:
                    bt = (block or {}).get("type")
                    if bt == "text" and (block.get("text") or "").strip():
                        txt = block["text"]
                        alog.event(run_id, "assistant_text", text=txt)
                        await add_step(run_id, "note", {"text": txt[:4000]})
                        _emit(run_id, label, {"kind": "text", "text": txt})
                    elif bt == "tool_use":
                        name = block.get("name") or ""
                        inp = _compact(block.get("input") or {})
                        tool_names[block.get("id") or ""] = name
                        alog.event(run_id, "tool_use", tool=name, input=block.get("input") or {})
                        await add_step(run_id, "tool", {"tool": name, "input": inp})
                        _emit(run_id, label, {"kind": "tool_use", "tool": name, "input": inp})
            elif t == "result":
                cost = ev.get("total_cost_usd") or ev.get("cost_usd")
                alog.event(run_id, "result", subtype=ev.get("subtype"), is_error=ev.get("is_error"),
                           cost_usd=cost, num_turns=ev.get("num_turns"), duration_ms=ev.get("duration_ms"),
                           text=str(ev.get("result") or ""))
                _emit(run_id, label, {"kind": "result", "cost_usd": cost,
                                      "duration_ms": ev.get("duration_ms"), "num_turns": ev.get("num_turns")})
            elif t == "error":
                last_error = str(ev.get("message") or "error")[:2000]
                alog.event(run_id, "cli_error", error=str(ev.get("message") or ""))
                await add_step(run_id, "error", {"text": last_error})
                _emit(run_id, label, {"kind": "error", "text": last_error})
    except Exception as exc:  # pragma: no cover — keep the loop alive
        last_error = f"{type(exc).__name__}: {exc}"[:2000]
        log.exception("auto-apply %d crashed", run_id)
        alog.event(run_id, "error", where="stream", error=last_error)
    finally:
        cfg_path.unlink(missing_ok=True)
        shutil.rmtree(work_dir, ignore_errors=True)

    async with Session() as db:
        run = await db.get(ApplyRun, run_id)
        if run is not None:
            if cost is not None:
                run.cost_usd = cost
            run.agent_token_hash = None
            if run_id in _CANCELLED or run.state == "cancelled":
                run.state = "cancelled"
                run.finished_at = run.finished_at or now_utc()
            elif run.state in LIVE_STATES:
                run.finished_at = now_utc()
                if last_error:
                    # A system problem (CLI / model / connection), not this job's
                    # fault: the run failed, the job is left as it was.
                    run.state = "failed"
                    run.error_message = f"The agent stopped with an error: {last_error}"[:4000]
                else:
                    run.state = "needs_human"
                    run.error_message = (
                        "The agent stopped without reporting a result — check the run's steps / log for "
                        "where it got to, then apply by hand or re-queue."
                    )
                    await settle_job(db, run, "needs_human", run.error_message)
            run.pending_question = None
            await db.commit()
            res = dict(run.result or {})
            user_id = run.user_id
            alog.event(run_id, "run_end", state=run.state, error=run.error_message, cost_usd=cost,
                       interventions=len(res.get("interventions") or []), skills_saved=res.get("skills_saved"),
                       confirmation=res.get("confirmation"))
        else:
            res, user_id = {}, None
    _CANCELLED.discard(run_id)
    _STOPPED.discard(run_id)
    alog.forget(run_id)

    # Skills come only from interventions: any site the user had to help on
    # that the agent didn't write a skill for gets one written here.
    if user_id is not None:
        saved = set(res.get("skills_saved") or [])
        by_domain: dict[str, list[dict]] = {}
        for iv in res.get("interventions") or []:
            if iv.get("domain") and iv["domain"] not in saved:
                by_domain.setdefault(iv["domain"], []).append(iv)
        for domain, ivs in by_domain.items():
            merged = {
                "domain": domain,
                "problem": "\n---\n".join(i.get("problem") or "" for i in ivs),
                "user_note": "\n---\n".join(i.get("user_note") or "" for i in ivs),
                "actions": [a for i in ivs for a in (i.get("actions") or [])][:120],
            }
            alog.RUN_ID.set(run_id)
            if await write_skill_from_intervention(user_id, merged):
                await add_step(run_id, "progress", {"text": f"Wrote the site skill for {domain} from your intervention."})


async def _fail(run_id: int, message: str) -> None:
    async with _session_factory()() as db:
        run = await db.get(ApplyRun, run_id)
        if run is not None:
            run.state, run.finished_at = "failed", now_utc()
            run.error_message = message[:4000]
            run.agent_token_hash = None
            await db.commit()


# What the runner is doing right now, straight from the runner (not the DB):
# the Auto Apply page shows it, so a run stuck in the wrong state is visible.
RUNNER: dict[str, Any] = {"alive": False, "heartbeat": None, "run_id": None, "since": None, "last_error": None}


def runner_status() -> dict:
    hb = RUNNER.get("heartbeat")
    age = (now_utc() - hb).total_seconds() if hb else None
    return {
        "alive": bool(RUNNER.get("alive")) and age is not None and age < TICK_SECONDS * 6 + 30,
        "heartbeat_age_s": round(age, 1) if age is not None else None,
        "current_run_id": RUNNER.get("run_id"),
        "since": RUNNER.get("since"),
        "last_error": RUNNER.get("last_error"),
    }


def cancel(run_id: int) -> None:
    _CANCELLED.add(run_id)


async def run_forever() -> None:
    """One run at a time (one browser). Runs left live by a restart are
    marked failed — their agent process is gone."""
    log.info("Auto-apply runner starting")
    try:
        async with _session_factory()() as db:
            await db.execute(
                update(ApplyRun)
                .where(ApplyRun.state.in_(LIVE_STATES))
                .values(state="failed", error_message="Interrupted by an app restart.",
                        finished_at=now_utc(), agent_token_hash=None)
            )
            await db.commit()
    except Exception:
        log.exception("auto-apply: startup cleanup failed")
    while True:
        try:
            async with _session_factory()() as db:
                busy = (await db.execute(select(ApplyRun.id).where(ApplyRun.state.in_(LIVE_STATES)).limit(1))).first()
                nxt = None if busy else (
                    await db.execute(
                        select(ApplyRun.id).where(ApplyRun.state == "queued").order_by(ApplyRun.id).limit(1)
                    )
                ).scalar_one_or_none()
            RUNNER.update(alive=True, heartbeat=now_utc())
            if nxt is not None:
                log.info("auto-apply runner: starting run %s", nxt)
                RUNNER.update(run_id=nxt, since=now_utc())
                try:
                    await execute(nxt)
                finally:
                    RUNNER.update(run_id=None, since=None, heartbeat=now_utc())
                continue
        except Exception as exc:
            RUNNER["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
            log.exception("auto-apply runner tick crashed; continuing")
        await asyncio.sleep(TICK_SECONDS)


async def run_for_token(db, token: str) -> Optional[ApplyRun]:
    if not token:
        return None
    h = hashlib.sha256(token.encode()).hexdigest()
    return (
        await db.execute(
            select(ApplyRun).where(ApplyRun.agent_token_hash == h, ApplyRun.state.in_(LIVE_STATES))
        )
    ).scalar_one_or_none()


async def credentials_for(db, user_id: int, host: Optional[str]) -> list[SiteCredential]:
    rows = (
        await db.execute(
            select(SiteCredential).where(
                SiteCredential.user_id == user_id,
                SiteCredential.deleted_at.is_(None),
                SiteCredential.domain != SIGNUP_DOMAIN,
            )
        )
    ).scalars().all()
    if host:
        rows = [r for r in rows if credential_matches(r.domain, host) or credential_matches(host, r.domain)]
    return list(rows)
