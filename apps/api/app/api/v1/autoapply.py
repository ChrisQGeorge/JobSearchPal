"""Auto-apply API (logic: app/skills/autoapply.py).

User endpoints
  POST   /autoapply/jobs/{job_id}/runs     — {instructions?, auto_submit?}: queue a run
  GET    /autoapply/runs                   — recent runs
  GET    /autoapply/runs/{id}              — one run + its steps
  POST   /autoapply/runs/{id}/answer       — {answer, remember?}: reply to the agent's question
  POST   /autoapply/runs/{id}/approve      — {approved, note?}: final-submit approval
  POST   /autoapply/runs/{id}/cancel
  GET    /autoapply/browser                — is the browser up, which tabs are open
  POST   /autoapply/browser/reset          — close tabs (only when no run is live)
  GET/POST/PUT/DELETE /autoapply/credentials[/{id}] — site logins (secrets write-only)
  GET/PUT/DELETE      /autoapply/skills[/{domain|id}] — learned site skills
  GET/POST/PUT/DELETE /autoapply/answers[/{id}]       — the answer bank
  GET    /autoapply/view-auth              — Caddy forward_auth for /browser-view/

Agent endpoint
  POST   /autoapply/agent-mcp              — MCP JSON-RPC for the running agent,
                                             authenticated by its per-run token
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.mcp import SUPPORTED_PROTOCOLS, _obj, _rpc_error, _rpc_result, _tool_text
from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user
from app.core.security import decode_access_token, decrypt_secret, encrypt_secret
from app.models.autoapply import ApplyRun, ApplyRunStep, QuestionAnswer, SiteCredential, SiteSkill
from app.models.jobs import Organization, TrackedJob
from app.models.user import User
from app.skills import autoapply as aa
from app.skills import autoapply_log as alog

router = APIRouter(prefix="/autoapply", tags=["autoapply"])


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---- Live view auth ------------------------------------------------------------

@router.get("/view-auth")
async def view_auth(request: Request) -> Response:
    """Caddy forward_auth for the noVNC live view: a normal browser session
    cookie only (agent / companion bearer tokens carry a `purpose` claim
    and don't get to watch or drive the browser)."""
    token = request.cookies.get(settings.COOKIE_NAME)
    payload = decode_access_token(token) if token else None
    if not payload or "sub" not in payload or payload.get("purpose"):
        return Response(status_code=401)
    return Response(status_code=204)


# ---- Runs --------------------------------------------------------------------------

class StartIn(BaseModel):
    instructions: Optional[str] = Field(default=None, max_length=4000)
    auto_submit: bool = False


def _run_out(r: ApplyRun, title: Optional[str] = None, company: Optional[str] = None) -> dict:
    res = r.result or {}
    return {
        "id": r.id,
        "job_id": r.tracked_job_id,
        "job_title": title,
        "company": company,
        "state": r.state,
        "apply_url": r.apply_url,
        "instructions": r.instructions,
        "auto_submit": bool(r.auto_submit),
        "model": r.model,
        "pending_question": r.pending_question,
        "awaiting": res.get("awaiting"),
        "in_browser": bool(res.get("in_browser")),
        "interventions": len(res.get("interventions") or []),
        "approved": res.get("approved"),
        "summary": res.get("summary"),
        "confirmation": res.get("confirmation"),
        "error": r.error_message,
        "cost_usd": float(r.cost_usd) if r.cost_usd is not None else None,
        "created_at": r.created_at,
        "started_at": r.started_at,
        "finished_at": r.finished_at,
    }


async def _owned_run(db: AsyncSession, user_id: int, run_id: int) -> ApplyRun:
    r = await db.get(ApplyRun, run_id)
    if r is None or r.user_id != user_id:
        raise HTTPException(status_code=404, detail="Run not found.")
    return r


@router.post("/jobs/{job_id:int}/runs")
async def start_run(
    job_id: int, payload: StartIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    from app.skills.outbox import apply_info, is_linkedin

    job = await db.get(TrackedJob, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found.")
    live = (
        await db.execute(
            select(ApplyRun.id).where(
                ApplyRun.tracked_job_id == job_id, ApplyRun.state.in_(("queued", *aa.LIVE_STATES))
            )
        )
    ).first()
    if live:
        raise HTTPException(status_code=409, detail="This job already has an auto-apply run queued or running.")
    url = job.source_url
    if is_linkedin(job):
        # Go straight to the company's own form when LinkedIn knows it.
        info = (await apply_info(db, user.id, [job.id])).get(job.id) or {}
        url = info.get("apply_link") or url
    if not url:
        raise HTTPException(status_code=409, detail="The job has no posting / apply URL.")
    run = ApplyRun(
        user_id=user.id, tracked_job_id=job.id, tier="agent", state="queued",
        apply_url=url[:2048], instructions=(payload.instructions or "").strip() or None,
        auto_submit=payload.auto_submit, result={},
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    return _run_out(run, job.title)


class BulkStartIn(BaseModel):
    job_ids: list[int] = Field(min_length=1, max_length=200)
    instructions: Optional[str] = Field(default=None, max_length=4000)
    auto_submit: bool = False


@router.post("/runs/bulk")
async def start_runs_bulk(
    payload: BulkStartIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    """Queue a run for each job (in the order given). Runs go one at a time;
    jobs that already have a queued/live run, or no URL, are skipped with
    the reason."""
    queued, skipped = [], []
    for jid in dict.fromkeys(payload.job_ids):
        try:
            r = await start_run(jid, StartIn(instructions=payload.instructions, auto_submit=payload.auto_submit),
                                db=db, user=user)
            queued.append(r["id"])
        except HTTPException as exc:
            skipped.append({"job_id": jid, "reason": exc.detail})
    return {"queued": queued, "skipped": skipped}


@router.get("/runs")
async def list_runs(
    limit: int = 50, offset: int = 0, job_id: Optional[int] = None,
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
) -> list[dict]:
    def base():
        stmt = (
            select(ApplyRun, TrackedJob.title, Organization.name)
            .join(TrackedJob, TrackedJob.id == ApplyRun.tracked_job_id)
            .outerjoin(Organization, Organization.id == TrackedJob.organization_id)
            .where(ApplyRun.user_id == user.id)
            .order_by(ApplyRun.id.desc())
        )
        if job_id is not None:
            stmt = stmt.where(ApplyRun.tracked_job_id == job_id)
        return stmt

    # Every live run (queued / running / waiting) is always included, with no
    # cap — the runner works oldest-first, so with a long queue the run in
    # progress would otherwise fall outside a newest-N window. Finished runs
    # are paged: `limit` per page starting at `offset` (newest first).
    live_states = ("queued", "running", "awaiting_user")
    live = (await db.execute(base().where(ApplyRun.state.in_(live_states)))).all()
    done = (await db.execute(
        base().where(ApplyRun.state.not_in(live_states)).offset(max(0, offset)).limit(max(1, min(limit, 500)))
    )).all()
    return [_run_out(r, t, c) for r, t, c in [*live, *done]]


@router.get("/runs/{run_id:int}")
async def get_run(
    run_id: int, after_step: int = 0,
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user),
) -> dict:
    r = await _owned_run(db, user.id, run_id)
    job = await db.get(TrackedJob, r.tracked_job_id)
    steps = (
        await db.execute(
            select(ApplyRunStep)
            .where(ApplyRunStep.run_id == run_id, ApplyRunStep.id > after_step)
            .order_by(ApplyRunStep.id)
            .limit(500)
        )
    ).scalars().all()
    out = _run_out(r, job.title if job else None)
    out["steps"] = [{"id": s.id, "ts": s.ts, "kind": s.kind, "payload": s.payload} for s in steps]
    return out


class AnswerIn(BaseModel):
    answer: str = Field(min_length=1, max_length=8000)
    remember: bool = False


@router.post("/runs/{run_id:int}/answer")
async def answer_run(
    run_id: int, payload: AnswerIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    r = await _owned_run(db, user.id, run_id)
    if r.state != "awaiting_user" or (r.result or {}).get("awaiting") == "approval":
        raise HTTPException(status_code=409, detail="The agent isn't waiting for an answer.")
    r.user_answer = payload.answer.strip()
    if payload.remember and r.pending_question:
        await aa.remember_answer(db, user.id, r.pending_question, r.user_answer, "user")
    await db.commit()
    return _run_out(r)


class ApproveIn(BaseModel):
    approved: bool
    note: Optional[str] = Field(default=None, max_length=4000)


@router.post("/runs/{run_id:int}/approve")
async def approve_run(
    run_id: int, payload: ApproveIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    r = await _owned_run(db, user.id, run_id)
    if r.state != "awaiting_user" or (r.result or {}).get("awaiting") != "approval":
        raise HTTPException(status_code=409, detail="The agent isn't asking to submit.")
    note = (payload.note or "").strip()
    r.user_answer = ("APPROVED" if payload.approved else "REJECTED") + (f": {note}" if note else "")
    await db.commit()
    return _run_out(r)


@router.post("/runs/{run_id:int}/cancel")
async def cancel_run(run_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    r = await _owned_run(db, user.id, run_id)
    if r.state in aa.FINAL_STATES:
        return _run_out(r)
    was_live = r.state in aa.LIVE_STATES
    r.state = "cancelled"
    r.finished_at = _now()
    r.pending_question = None
    await db.commit()
    if was_live:
        aa.cancel(run_id)
    return _run_out(r)


class SettingsIn(BaseModel):
    not_interested_conditions: Optional[str] = Field(default=None, max_length=8000)


@router.get("/settings")
async def read_settings(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    return await aa.get_settings(db, user.id)


@router.put("/settings")
async def put_settings(
    payload: SettingsIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    return await aa.save_settings(db, user.id, payload.model_dump())


@router.get("/needs-you")
async def needs_you(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> list[dict]:
    """Jobs auto-apply handed to the user (status=awaiting_human with an
    auto-apply reason), newest first, with the run that parked them."""
    rows = (
        await db.execute(
            select(TrackedJob.id, TrackedJob.title, Organization.name, TrackedJob.awaiting_human_reason,
                   TrackedJob.awaiting_human_resolution, TrackedJob.updated_at)
            .outerjoin(Organization, Organization.id == TrackedJob.organization_id)
            .where(TrackedJob.user_id == user.id, TrackedJob.deleted_at.is_(None),
                   TrackedJob.status == "awaiting_human",
                   TrackedJob.awaiting_human_reason.like("Auto-apply run #%"))
            .order_by(TrackedJob.updated_at.desc())
        )
    ).all()
    live = {
        jid for (jid,) in (await db.execute(
            select(ApplyRun.tracked_job_id).where(
                ApplyRun.user_id == user.id, ApplyRun.state.in_(("queued", *aa.LIVE_STATES)))
        )).all()
    }
    return [
        {"job_id": r[0], "job_title": r[1], "company": r[2], "reason": r[3], "resolution": r[4],
         "updated_at": r[5], "queued": r[0] in live}
        for r in rows
    ]


class RetryIn(BaseModel):
    resolution: Optional[str] = Field(default=None, max_length=8000)
    auto_submit: bool = False


@router.post("/jobs/{job_id:int}/retry")
async def retry_job(
    job_id: int, payload: RetryIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    """Save the resolution to the job's awaiting-human request (the next run
    reads it) and queue one new attempt at the back of the queue."""
    job = await db.get(TrackedJob, job_id)
    if job is None or job.user_id != user.id:
        raise HTTPException(status_code=404, detail="Job not found.")
    if payload.resolution is not None:
        job.awaiting_human_resolution = payload.resolution.strip() or None
        await db.commit()
    return await start_run(job_id, await _retry_options(db, job_id), db=db, user=user)


async def _retry_options(db: AsyncSession, job_id: int) -> StartIn:
    """A retry keeps the last run's instructions and auto-submit choice."""
    last = (
        await db.execute(
            select(ApplyRun).where(ApplyRun.tracked_job_id == job_id).order_by(ApplyRun.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    return StartIn(instructions=last.instructions if last else None, auto_submit=bool(last and last.auto_submit))


def is_auto_apply_request(job: TrackedJob) -> bool:
    return (job.awaiting_human_reason or "").startswith("Auto-apply run #")


async def requeue_after_resolution(db: AsyncSession, user: User, job: TrackedJob) -> Optional[int]:
    """Called when a resolution is written to an auto-apply awaiting-human
    request (job page, Needs you, MCP): queue a new attempt at the back of
    the queue. Returns the run id, or None when nothing was queued."""
    if job.status != "awaiting_human" or not is_auto_apply_request(job) or not (job.awaiting_human_resolution or "").strip():
        return None
    try:
        r = await start_run(job.id, await _retry_options(db, job.id), db=db, user=user)
    except HTTPException as exc:  # already queued / no URL
        alog.event(None, "requeue_skipped", job_id=job.id, reason=str(exc.detail))
        return None
    alog.event(r["id"], "requeued_after_resolution", job_id=job.id)
    return r["id"]


@router.get("/runner")
async def runner(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    """What the runner is doing (from the runner itself) next to what the DB
    says about that run — a mismatch means a run is stuck in the wrong state."""
    st = aa.runner_status()
    if st["current_run_id"]:
        r = await db.get(ApplyRun, st["current_run_id"])
        if r is not None and r.user_id == user.id:
            job = await db.get(TrackedJob, r.tracked_job_id)
            st["current_run"] = _run_out(r, job.title if job else None)
    queued = (
        await db.execute(select(ApplyRun.id).where(ApplyRun.user_id == user.id, ApplyRun.state == "queued"))
    ).all()
    st["queued"] = len(queued)
    return st


@router.get("/runs/{run_id:int}/log")
async def run_log(run_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    """The run's full diagnostic log (JSON lines) — send this when a run
    misbehaves. Stored secrets are scrubbed."""
    await _owned_run(db, user.id, run_id)
    text = alog.read(run_id)
    if text is None:
        raise HTTPException(status_code=404, detail="No log for this run (it may predate logging).")
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="auto-apply-run-{run_id}.jsonl"'},
    )


@router.get("/diagnostics")
async def diagnostics(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    """One-click setup check: every piece a run depends on, with the error
    text when something is off."""
    import httpx

    from app.skills.model_settings import get_model_for
    from app.skills.runner import claude_is_available

    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})

    signup = await aa.signup_identity(db, user.id)
    n_creds = len(await aa.credentials_for(db, user.id, None))
    n_skills = len((await db.execute(select(SiteSkill.id).where(SiteSkill.user_id == user.id))).all())
    recent = (
        await db.execute(
            select(ApplyRun).where(ApplyRun.user_id == user.id).order_by(ApplyRun.id.desc()).limit(5)
        )
    ).scalars().all()
    await db.commit()  # no DB connection held across the probes below

    try:
        h = await aa.browser_call("GET", "/health", timeout=8)
        add("Browser container (vault helper)", bool(h.get("connected")),
            f"Chrome connected, {len(h.get('tabs') or [])} tab(s)" if h.get("connected") else f"Reachable, but Chrome isn't: {h.get('error')}")
    except aa.BrowserError as exc:
        add("Browser container (vault helper)", False, str(exc))
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.post(
                aa.MCP_BROWSER_URL,
                json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                      "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                 "clientInfo": {"name": "jsp-diagnostics", "version": "1"}}},
                headers={"Accept": "application/json, text/event-stream"},
            )
        add("Playwright MCP (the agent's browser tools)", r.status_code < 400,
            f"HTTP {r.status_code} from {aa.MCP_BROWSER_URL}" + ("" if r.status_code < 400 else f": {r.text[:300]}"))
    except httpx.HTTPError as exc:
        add("Playwright MCP (the agent's browser tools)", False, f"{type(exc).__name__}: {exc} ({aa.MCP_BROWSER_URL})")
    cli_ok = await claude_is_available()
    add("Claude Code CLI", cli_ok, "available" if cli_ok else "not found / not runnable in the api container")
    add("Model for auto-apply", True, get_model_for("auto_apply") or "(CLI default — set one on Settings → Models)")
    try:
        aa.APPLY_FILES.mkdir(parents=True, exist_ok=True)
        probe = aa.APPLY_FILES / ".write-test"
        probe.write_text("ok")
        probe.unlink()
        add("Shared upload folder", True, f"{aa.APPLY_FILES} writable")
    except OSError as exc:
        add("Shared upload folder", False, f"{aa.APPLY_FILES}: {exc}")
    try:
        alog.LOG_DIR.mkdir(parents=True, exist_ok=True)
        add("Run logs folder", True, str(alog.LOG_DIR))
    except OSError as exc:
        add("Run logs folder", False, f"{alog.LOG_DIR}: {exc}")
    add("Standard sign-up account", bool(signup and signup.username and signup.encrypted_password),
        f"{signup.username}" if signup and signup.username else "not set — the agent will ask you to create accounts")
    add("Site logins / skills", True, f"{n_creds} login(s), {n_skills} skill(s)")
    return {
        "ok": all(c["ok"] for c in checks if c["name"] != "Standard sign-up account"),
        "checks": checks,
        "recent_runs": [{"id": r.id, "state": r.state, "error": r.error_message, "model": r.model} for r in recent],
    }


# ---- Browser -----------------------------------------------------------------------

@router.get("/browser")
async def browser_status(db: AsyncSession = Depends(get_db), _: User = Depends(get_current_user)) -> dict:
    await db.commit()  # nothing to hold across the HTTP call
    try:
        return {"reachable": True, **await aa.browser_call("GET", "/health", timeout=8)}
    except aa.BrowserError as exc:
        return {"reachable": False, "error": str(exc)}


@router.post("/browser/reset")
async def browser_reset(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    live = (await db.execute(select(ApplyRun.id).where(ApplyRun.state.in_(aa.LIVE_STATES)).limit(1))).first()
    if live:
        raise HTTPException(status_code=409, detail="A run is using the browser — cancel it first.")
    await db.commit()
    try:
        await aa.browser_call("POST", "/reset")
    except aa.BrowserError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True}


# ---- Credentials (secrets are write-only) -----------------------------------------

class CredentialIn(BaseModel):
    domain: str = Field(min_length=3, max_length=255)
    label: str = Field(min_length=1, max_length=255)
    username: Optional[str] = Field(default=None, max_length=255)
    password: Optional[str] = Field(default=None, max_length=1000)
    totp_secret: Optional[str] = Field(default=None, max_length=200)
    notes: Optional[str] = Field(default=None, max_length=2000)
    clear_password: bool = False
    clear_totp: bool = False


def _cred_out(c: SiteCredential) -> dict:
    return {
        "id": c.id, "domain": c.domain, "label": c.label, "username": c.username,
        "has_password": bool(c.encrypted_password), "has_totp": bool(c.encrypted_totp),
        "notes": c.notes, "last_used_at": c.last_used_at, "updated_at": c.updated_at,
    }


def _apply_cred(c: SiteCredential, p: CredentialIn) -> None:
    domain = aa.host_of(p.domain)
    if "." not in domain:
        raise HTTPException(status_code=422, detail="Domain must look like linkedin.com or acme.wd5.myworkdayjobs.com.")
    c.domain, c.label = domain, p.label.strip()
    c.username = (p.username or "").strip() or None
    c.notes = (p.notes or "").strip() or None
    if p.password:
        c.encrypted_password = encrypt_secret(p.password)
    elif p.clear_password:
        c.encrypted_password = None
    if p.totp_secret and p.totp_secret.strip():
        try:
            aa.totp_now(p.totp_secret)
        except Exception:
            raise HTTPException(status_code=422, detail="That authenticator secret isn't valid base32.")
        c.encrypted_totp = encrypt_secret(p.totp_secret.strip())
    elif p.clear_totp:
        c.encrypted_totp = None


@router.get("/credentials")
async def list_credentials(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> list[dict]:
    rows = (
        await db.execute(
            select(SiteCredential)
            .where(
                SiteCredential.user_id == user.id,
                SiteCredential.deleted_at.is_(None),
                SiteCredential.domain != aa.SIGNUP_DOMAIN,
            )
            .order_by(SiteCredential.domain, SiteCredential.label)
        )
    ).scalars().all()
    return [_cred_out(c) for c in rows]


@router.post("/credentials", status_code=201)
async def create_credential(
    payload: CredentialIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    c = SiteCredential(user_id=user.id, domain="", label="")
    _apply_cred(c, payload)
    db.add(c)
    await db.commit()
    await db.refresh(c)
    return _cred_out(c)


async def _owned_cred(db: AsyncSession, user_id: int, cred_id: int) -> SiteCredential:
    c = await db.get(SiteCredential, cred_id)
    if c is None or c.user_id != user_id or c.deleted_at is not None or c.domain == aa.SIGNUP_DOMAIN:
        raise HTTPException(status_code=404, detail="Credential not found.")
    return c


@router.put("/credentials/{cred_id:int}")
async def update_credential(
    cred_id: int, payload: CredentialIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    c = await _owned_cred(db, user.id, cred_id)
    _apply_cred(c, payload)
    await db.commit()
    await db.refresh(c)
    return _cred_out(c)


@router.delete("/credentials/{cred_id:int}", status_code=204)
async def delete_credential(cred_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    c = await _owned_cred(db, user.id, cred_id)
    c.deleted_at = _now()
    c.encrypted_password = None
    c.encrypted_totp = None
    await db.commit()
    return Response(status_code=204)


# ---- Standard sign-up account ---------------------------------------------------------
# The email + password the agent uses to CREATE accounts on sites with no
# stored login (e.g. a company's own Workday career site, which wants a new
# account every time). Each account it creates is saved as a site login for
# that exact host, so the next visit signs in instead.

class SignupIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: Optional[str] = Field(default=None, max_length=1000)


@router.get("/signup")
async def get_signup(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    c = await aa.signup_identity(db, user.id)
    return {"email": c.username if c else None, "has_password": bool(c and c.encrypted_password)}


@router.put("/signup")
async def save_signup(payload: SignupIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    email = payload.email.strip()
    if "@" not in email:
        raise HTTPException(status_code=422, detail="That doesn't look like an email address.")
    c = await aa.signup_identity(db, user.id)
    if c is None:
        if not payload.password:
            raise HTTPException(status_code=422, detail="Set a password for new accounts.")
        c = SiteCredential(user_id=user.id, domain=aa.SIGNUP_DOMAIN, label="Standard sign-up account")
        db.add(c)
    c.username = email
    if payload.password:
        c.encrypted_password = encrypt_secret(payload.password)
    await db.commit()
    return {"email": c.username, "has_password": bool(c.encrypted_password)}


@router.delete("/signup", status_code=204)
async def delete_signup(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    c = await aa.signup_identity(db, user.id)
    if c is not None:
        c.deleted_at = _now()
        c.encrypted_password = None
        await db.commit()
    return Response(status_code=204)


# ---- Site skills -------------------------------------------------------------------

class SkillIn(BaseModel):
    content_md: str = Field(min_length=1, max_length=30_000)


def _skill_out(s: SiteSkill) -> dict:
    return {"id": s.id, "domain": s.domain, "content_md": s.content_md, "updated_by": s.updated_by,
            "runs_used": s.runs_used, "updated_at": s.updated_at}


@router.get("/skills")
async def list_skills(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> list[dict]:
    rows = (
        await db.execute(select(SiteSkill).where(SiteSkill.user_id == user.id).order_by(SiteSkill.domain))
    ).scalars().all()
    return [_skill_out(s) for s in rows]


async def upsert_skill(db: AsyncSession, user_id: int, domain: str, content: str, by: str) -> SiteSkill:
    key = aa.site_key(domain)
    if "." not in key:
        raise ValueError("domain must look like greenhouse.io")
    s = (
        await db.execute(select(SiteSkill).where(SiteSkill.user_id == user_id, SiteSkill.domain == key))
    ).scalar_one_or_none()
    if s is None:
        s = SiteSkill(user_id=user_id, domain=key, content_md=content, updated_by=by, runs_used=0)
        db.add(s)
    else:
        s.content_md, s.updated_by = content, by
    return s


@router.put("/skills/{domain}")
async def save_skill(
    domain: str, payload: SkillIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    try:
        s = await upsert_skill(db, user.id, domain, payload.content_md.strip(), "user")
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await db.commit()
    await db.refresh(s)
    return _skill_out(s)


@router.delete("/skills/{skill_id:int}", status_code=204)
async def delete_skill(skill_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    s = await db.get(SiteSkill, skill_id)
    if s is None or s.user_id != user.id:
        raise HTTPException(status_code=404, detail="Skill not found.")
    await db.delete(s)
    await db.commit()
    return Response(status_code=204)


# ---- Answer bank -------------------------------------------------------------------

class QAIn(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    answer: str = Field(min_length=1, max_length=8000)


@router.get("/answers")
async def list_answers(db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> list[dict]:
    rows = (
        await db.execute(
            select(QuestionAnswer).where(QuestionAnswer.user_id == user.id).order_by(QuestionAnswer.updated_at.desc())
        )
    ).scalars().all()
    return [{"id": r.id, "question": r.question_text, "answer": r.answer, "source": r.source,
             "updated_at": r.updated_at} for r in rows]


@router.post("/answers", status_code=201)
async def add_answer(payload: QAIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> dict:
    await aa.remember_answer(db, user.id, payload.question, payload.answer, "manual")
    await db.commit()
    return {"ok": True}


@router.put("/answers/{qa_id:int}")
async def edit_answer(
    qa_id: int, payload: QAIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    r = await db.get(QuestionAnswer, qa_id)
    if r is None or r.user_id != user.id:
        raise HTTPException(status_code=404, detail="Answer not found.")
    r.question_text = payload.question.strip()
    r.question_hash = aa.question_hash(r.question_text)
    r.answer = payload.answer.strip()
    r.source = "manual"
    await db.commit()
    return {"ok": True}


@router.delete("/answers/{qa_id:int}", status_code=204)
async def delete_answer(qa_id: int, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)) -> Response:
    r = await db.get(QuestionAnswer, qa_id)
    if r is None or r.user_id != user.id:
        raise HTTPException(status_code=404, detail="Answer not found.")
    await db.delete(r)
    await db.commit()
    return Response(status_code=204)


# ---- Agent MCP ---------------------------------------------------------------------

_S = {"type": "string"}
AGENT_TOOLS: list[dict] = [
    {"name": "get_application_materials",
     "description": "Call this first. The applicant's core profile: contact details (email, phone, address, profile URLs), names, demographics, work authorization, preferences, standard answers, sign-up email, the job and the files to upload — plus a list of further sections to fetch with get_profile_section.",
     "inputSchema": _obj({})},
    {"name": "get_profile_section",
     "description": "One section of the applicant's saved data: work_history, education, certifications, languages, skills, resume_text, cover_letter_text, job_description (or any core section). Long sections are paged — pass page=2, 3… as the reply says.",
     "inputSchema": _obj({"section": _S, "page": {"type": "integer"}}, ["section"])},
    {"name": "search_profile",
     "description": "Search ALL of the applicant's saved data (contact, demographics, work history, education, skills, resume text, …) plus the answer bank for the given words. Use before asking the user anything.",
     "inputSchema": _obj({"query": _S}, ["query"])},
    {"name": "list_credentials",
     "description": "Stored logins (id, domain, label, username — never the password). Pass the site's host (e.g. acme.wd5.myworkdayjobs.com) to get only the ones for it.",
     "inputSchema": _obj({"host": _S})},
    {"name": "type_credential",
     "description": "Type a stored login value into the field that currently has focus — click the field first. field: username | password | totp_code. You never see the value. Refused if the focused field isn't on the credential's site.",
     "inputSchema": _obj({"credential_id": {"type": "integer"}, "field": {"type": "string", "enum": ["username", "password", "totp_code"]}},
                         ["credential_id", "field"])},
    {"name": "create_site_account",
     "description": "For a site with no stored login that requires an account: get a credential for this exact host that uses the user's standard sign-up email + password (saved so later visits can sign in). Then fill the sign-up form with type_credential (email → username; password and confirm-password → password). Fails if no standard sign-up account is set up.",
     "inputSchema": _obj({"host": _S}, ["host"])},
    {"name": "get_site_skill",
     "description": "The learned playbook for a site (by host or domain), or a note that none exists yet.",
     "inputSchema": _obj({"domain": _S}, ["domain"])},
    {"name": "save_site_skill",
     "description": "Only for a site where the user had to step in during this run: replace its playbook with an updated, concise markdown version built from the user's explanation and recorded actions (merge with the existing one; no personal data, typed values, answers or credentials).",
     "inputSchema": _obj({"domain": _S, "content_md": _S}, ["domain", "content_md"])},
    {"name": "recall_answers",
     "description": "Search the applicant's saved answers to application questions. query = a few words from the question; omit to list recent ones.",
     "inputSchema": _obj({"query": _S})},
    {"name": "remember_answer",
     "description": "Save a question/answer pair for future applications — only facts the user stated or that are in the materials.",
     "inputSchema": _obj({"question": _S, "answer": _S}, ["question", "answer"])},
    {"name": "report_progress",
     "description": "Tell the user what you're doing (shown live on the Auto Apply page).",
     "inputSchema": _obj({"message": _S}, ["message"])},
    {"name": "ask_user",
     "description": "Hand the job to the user and END this attempt: the job goes to their awaiting-human list with your question as the reason (put every missing answer in it), and the next attempt gets their resolution. in_browser=true when it's a site problem (CAPTCHA, verification code, an account you can't create, a widget or page you can't get past) — say exactly what and where. Returns PARKED; stop then.",
     "inputSchema": _obj({"question": _S, "in_browser": {"type": "boolean"}}, ["question"])},
    {"name": "wait_for_email_code",
     "description": "A site just emailed a verification code or link (sign-up confirmation, login code, 'verify your email'): trigger the email FIRST (submit the form / click 'send code'), then call this. It watches the applicant's inbox for mail that arrived in the last few minutes and returns the newest matching emails with the codes and verification links found in them. hint = the company or site name (e.g. 'workday', 'greenhouse', 'Acme') to pick the right email. Type the code into the page, or open the link with the browser. Only ask_user if this returns nothing.",
     "inputSchema": _obj({"hint": _S, "max_wait_seconds": {"type": "integer"}})},
    {"name": "request_submit_approval",
     "description": "Before the final submit: summarize what you entered and wait for the user. Returns 'APPROVED…' or 'REJECTED: <note>'. Not needed when auto-submit is on (returns APPROVED immediately).",
     "inputSchema": _obj({"summary": _S}, ["summary"])},
    {"name": "finish",
     "description": "End the run. status: submitted (only after a real submit + confirmation) | needs_human (you can't finish: summary = exactly what a person must do or answer; the job goes to the user's awaiting-human list) | not_interested (the posting is closed / can't be applied for, or one of the user's not-interested conditions clearly applies: summary = which one + the words on the page that show it).",
     "inputSchema": _obj({"status": {"type": "string", "enum": ["submitted", "needs_human", "not_interested"]}, "summary": _S, "confirmation": _S},
                         ["status", "summary"])},
]
_TOOL_NAMES = {t["name"] for t in AGENT_TOOLS}


async def _agent_tool(run_id: int, user_id: int, name: str, a: dict) -> tuple[Any, bool]:
    """(result, is_error). Long waits (ask_user / approval) hold no DB session."""
    Session = aa._session_factory()
    label = f"Auto-apply run #{run_id}"
    if name == "report_progress":
        msg = str(a.get("message") or "")[:2000]
        await aa.add_step(run_id, "progress", {"text": msg})
        aa._emit(run_id, label, {"kind": "text", "text": msg})
        return "ok", False
    if name == "ask_user":
        q = str(a.get("question") or "").strip()
        if not q:
            return "question is required", True
        return await aa.park_for_question(run_id, q, label, bool(a.get("in_browser"))), False
    if name == "wait_for_email_code":
        from datetime import datetime as _dt, timedelta as _td, timezone as _tz
        from urllib.parse import urlparse

        from app.skills.email_automation import wait_for_verification_email

        hint = str(a.get("hint") or "").strip()[:200]
        if not hint:
            async with Session() as db:
                run = await db.get(ApplyRun, run_id)
                hint = urlparse((run.apply_url if run else "") or "").hostname or ""
        try:
            wait = int(a.get("max_wait_seconds") or 300)
        except (TypeError, ValueError):
            wait = 300
        await aa.add_step(run_id, "progress", {"text": f"Watching the inbox for a verification email ({hint or 'any sender'})…"})
        aa._emit(run_id, label, {"kind": "text", "text": "Waiting for a verification email…"})
        # Mail sent just before the call counts: the agent triggers the
        # email, then asks.
        out = await wait_for_verification_email(user_id, _dt.now(_tz.utc) - _td(minutes=5), hint, wait)
        n = len(out.get("messages") or [])
        await aa.add_step(run_id, "progress", {"text": (
            out.get("error") or (f"Found {n} verification email(s)." if out.get("found") else "No verification email arrived.")
        )})
        return out, bool(out.get("error"))
    if name == "request_submit_approval":
        summary = str(a.get("summary") or "").strip()
        async with Session() as db:
            run = await db.get(ApplyRun, run_id)
            if run.auto_submit:
                res = dict(run.result or {})
                res["approved"] = True
                run.result = res
                await db.commit()
                await aa.add_step(run_id, "progress", {"text": "Auto-submit is on — submitting.", "summary": summary[:4000]})
                return "APPROVED (auto-submit is on)", False
        return await aa.wait_for_user(run_id, f"Ready to submit?\n\n{summary}", "approval", label), False
    if name == "finish":
        status = a.get("status")
        if status not in ("submitted", "needs_human", "not_interested", "failed"):
            return "status must be submitted, needs_human or not_interested", True
        if status != "submitted" and not str(a.get("summary") or "").strip():
            return "summary is required: say what a person must do / why it's not worth applying", True
        return await aa.finish_run(run_id, status, str(a.get("summary") or ""), a.get("confirmation")), False

    async with Session() as db:
        if name in ("get_application_materials", "get_profile_section", "search_profile"):
            run = await db.get(ApplyRun, run_id)
            job = await db.get(TrackedJob, run.tracked_job_id)
            files = {}
            d = aa.APPLY_FILES / f"run-{run_id}"
            if d.is_dir():
                for p in sorted(d.iterdir()):
                    files["cover_letter" if "Cover" in p.name else "resume"] = str(p)
            m = await aa.build_materials(db, user_id, job, files)
            if name == "get_application_materials":
                return aa.core_materials(m, run.apply_url), False
            if name == "get_profile_section":
                out = aa.profile_section(m, str(a.get("section") or ""), int(a.get("page") or 1))
                return out, "error" in out
            hits = aa.search_materials(m, await aa.recall_answers(db, user_id, None), str(a.get("query") or ""))
            return (hits or f"Nothing saved matches {a.get('query')!r} — try other words or a synonym."), False
        if name == "list_credentials":
            rows = await aa.credentials_for(db, user_id, a.get("host"))
            return [{"id": c.id, "domain": c.domain, "label": c.label, "username": c.username,
                     "has_password": bool(c.encrypted_password), "has_totp": bool(c.encrypted_totp),
                     "notes": c.notes} for c in rows], False
        if name == "type_credential":
            c = await db.get(SiteCredential, int(a.get("credential_id") or 0))
            if c is None or c.user_id != user_id or c.deleted_at is not None or c.domain == aa.SIGNUP_DOMAIN:
                return "No such credential.", True
            field = a.get("field")
            if field == "username":
                value = c.username
            elif field == "password":
                value = decrypt_secret(c.encrypted_password) if c.encrypted_password else None
            elif field == "totp_code":
                value = aa.totp_now(decrypt_secret(c.encrypted_totp)) if c.encrypted_totp else None
            else:
                return "field must be username, password or totp_code", True
            if not value:
                return f"That credential has no {field} stored — ask the user.", True
            alog.add_secret(run_id, value)  # scrubbed from the run log if it ever echoes back
            domain = c.domain
            c.last_used_at = _now()
            await db.commit()
        elif name == "create_site_account":
            host = aa.host_of(a.get("host"))
            if "." not in host:
                return "host must be the site's host name, e.g. acme.wd5.myworkdayjobs.com", True
            for c in await aa.credentials_for(db, user_id, host):
                if aa.host_of(c.domain) == host:
                    return {"credential_id": c.id, "domain": c.domain, "username": c.username,
                            "note": "A login for this host already exists — sign in with it."}, False
            signup = await aa.signup_identity(db, user_id)
            if signup is None or not signup.username or not signup.encrypted_password:
                return ("No standard sign-up account is set up (Auto Apply → Site logins). "
                        "Ask the user to create the account or set one up."), True
            c = SiteCredential(
                user_id=user_id, domain=host, label="Created by auto-apply",
                username=signup.username, encrypted_password=signup.encrypted_password,
                notes=f"Account created during auto-apply run #{run_id}.",
            )
            db.add(c)
            await db.commit()
            await db.refresh(c)
            await aa.add_step(run_id, "progress", {"text": f"Creating an account on {host} with your standard sign-up email."})
            return {"credential_id": c.id, "domain": host, "username": c.username,
                    "note": "Saved as a login for this host. Fill the sign-up form with type_credential."}, False
        elif name == "get_site_skill":
            key = aa.site_key(a.get("domain"))
            s = (
                await db.execute(select(SiteSkill).where(SiteSkill.user_id == user_id, SiteSkill.domain == key))
            ).scalar_one_or_none()
            return (s.content_md if s else f"No skill for {key} yet — you'll write the first one."), False
        elif name == "save_site_skill":
            content = str(a.get("content_md") or "").strip()[:30_000]
            if not content:
                return "content_md is required", True
            key = aa.site_key(a.get("domain"))
            run = await db.get(ApplyRun, run_id)
            helped = {iv.get("domain") for iv in (run.result or {}).get("interventions") or []}
            if key not in helped:
                return (
                    f"Not saved: skills are only written for sites where the user had to step in, and "
                    f"they haven't on {key} in this run. If {key} is giving you trouble, ask the user "
                    f"(ask_user with in_browser=true)."
                ), True
            try:
                s = await upsert_skill(db, user_id, key, content, "agent")
            except ValueError as exc:
                return str(exc), True
            res = dict(run.result or {})
            res["skills_saved"] = sorted({*res.get("skills_saved", []), s.domain})
            run.result = res
            await db.commit()
            await aa.add_step(run_id, "progress", {"text": f"Updated the site skill for {s.domain}."})
            return f"Saved the skill for {s.domain}.", False
        elif name == "recall_answers":
            return await aa.recall_answers(db, user_id, a.get("query")), False
        elif name == "remember_answer":
            await aa.remember_answer(db, user_id, str(a.get("question") or ""), str(a.get("answer") or ""), "agent")
            await db.commit()
            return "Saved.", False
        else:
            return f"Unknown tool {name}", True

    # type_credential — the HTTP call happens with no DB session open, and
    # the secret goes straight to the vault helper, never into a reply.
    try:
        out = await aa.browser_call("POST", "/type", {"text": value, "domain": domain})
    except aa.BrowserError as exc:
        return str(exc), True
    await aa.add_step(run_id, "progress", {"text": f"Typed the stored {field.replace('_', ' ')} on {out.get('host')}."})
    return f"Typed the {field.replace('_', ' ')} into the focused field on {out.get('host')}.", False


async def _agent_dispatch(msg: dict, run_id: int, user_id: int) -> Optional[dict]:
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
        return _rpc_error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
    method, req_id, params = msg["method"], msg.get("id"), msg.get("params") or {}
    if "id" not in msg:
        return None
    if method == "initialize":
        requested = params.get("protocolVersion")
        return _rpc_result(req_id, {
            "protocolVersion": requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "jsp-auto-apply", "version": "1.0.0"},
        })
    if method == "ping":
        return _rpc_result(req_id, {})
    if method == "tools/list":
        return _rpc_result(req_id, {"tools": AGENT_TOOLS})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name not in _TOOL_NAMES or not isinstance(args, dict):
            return _rpc_error(req_id, -32602, f"Unknown tool: {name}")
        alog.RUN_ID.set(run_id)
        with alog.timer() as t:
            try:
                out, is_err = await _agent_tool(run_id, user_id, name, args)
            except Exception as exc:  # surface, don't crash the agent's session
                out, is_err = f"{type(exc).__name__}: {exc}", True
                alog.event(run_id, "error", where=f"agent tool {name}", error=out)
        alog.event(run_id, "tool_error" if is_err else "agent_tool", tool=name, args=args, ms=t.ms,
                   result=out if isinstance(out, str) else json.dumps(out, default=str))
        return _rpc_result(req_id, _tool_text(out, is_error=is_err))
    return _rpc_error(req_id, -32601, f"Method not found: {method}")


@router.post("/agent-mcp")
async def agent_mcp(request: Request) -> Response:
    auth = request.headers.get("authorization") or ""
    token = auth.split(" ", 1)[1].strip() if auth.lower().startswith("bearer ") else ""
    async with aa._session_factory()() as db:
        run = await aa.run_for_token(db, token)
        ids = (run.id, run.user_id) if run else None
    if ids is None:
        return JSONResponse({"error": "invalid or expired run token"}, status_code=401)
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse(_rpc_error(None, -32700, "Parse error"), status_code=400)
    if isinstance(body, list):
        replies = [r for r in [await _agent_dispatch(m, *ids) for m in body] if r]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await _agent_dispatch(body, *ids)
    return JSONResponse(reply) if reply is not None else Response(status_code=202)


@router.get("/agent-mcp")
async def agent_mcp_get() -> Response:
    return Response(status_code=405)
