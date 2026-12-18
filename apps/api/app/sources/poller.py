"""Source-poller background worker.

Tick loop: every PoLL_TICK_SECONDS, scan all enabled JobSource rows
whose `last_polled_at` is older than `poll_interval_hours` and pull
fresh leads from the matching adapter. Leads are deduped on
`(source_id, external_id)`, filtered by per-source filters, and
rejected if they expired before they were even surfaced (rare, but
upstream `posted_at` can be ancient on first poll).

The worker also expires leads: any `state=new` row whose `expires_at`
has passed gets flipped to `state=expired` so the UI can hide it.

Single-tenant deployment, so there's exactly one poller per process.
Coordination across replicas would need a real lock; not in scope."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.database import BgSessionLocal as SessionLocal  # background pool
from app.models.sources import JobLead, JobSource
from app.sources import ADAPTERS

log = logging.getLogger(__name__)

# Wake every minute. Per-source schedule is enforced inside the tick.
POLL_TICK_SECONDS = 60
# Large Bright Data discovery runs can take tens of minutes; past this a
# parked snapshot is abandoned with an error instead of polled forever.
PENDING_GIVE_UP = timedelta(hours=3)


def _now() -> datetime:
    return datetime.now(tz=timezone.utc)


def _filter_reason(lead: dict[str, Any], filters: Optional[dict]) -> Optional[str]:
    """Which per-source filter drops this lead, or None when it passes.

    Filter shape (all optional):
      {
        "title_include": "react|frontend",  # regex, must match
        "title_exclude": "principal|staff", # regex, must NOT match
        "location_include": "remote|new york",
        "location_exclude": "germany",
        "remote_only": true,
      }
    """
    if not filters:
        return None
    title = (lead.get("title") or "").lower()
    location = (lead.get("location") or "").lower()
    remote = (lead.get("remote_policy") or "").lower()
    try:
        inc_t = filters.get("title_include")
        if inc_t and not re.search(inc_t, title, re.IGNORECASE):
            return "title_include"
        exc_t = filters.get("title_exclude")
        if exc_t and re.search(exc_t, title, re.IGNORECASE):
            return "title_exclude"
        inc_l = filters.get("location_include")
        if inc_l and not re.search(inc_l, location, re.IGNORECASE):
            return "location_include"
        exc_l = filters.get("location_exclude")
        if exc_l and re.search(exc_l, location, re.IGNORECASE):
            return "location_exclude"
        # Only a KNOWN non-remote job is dropped. Many sources (Bright Data
        # LinkedIn records especially) don't say, and treating "unknown"
        # as "not remote" dropped nearly every lead.
        if filters.get("remote_only") and remote and remote != "remote":
            return "remote_only"
    except re.error:
        # A malformed user regex shouldn't break the whole poll — log and
        # treat the filter as a no-op for that field.
        log.warning("source filter regex invalid: %r", filters)
    return None


def _matches_filters(lead: dict[str, Any], filters: Optional[dict]) -> bool:
    return _filter_reason(lead, filters) is None


async def _adapter_fetch(
    kind: str,
    slug_or_url: str,
    ctx: dict[str, Any],
) -> list[dict[str, Any]]:
    fn = ADAPTERS.get(kind)
    if fn is None:
        raise ValueError(f"Unknown source kind: {kind!r}")
    return await fn(slug_or_url, ctx)


async def _build_ctx(
    db: AsyncSession, source: JobSource
) -> dict[str, Any]:
    """Per-kind context dict — credentials for paid sources, filter
    pass-through for everything. Adapters that don't need any of this
    just ignore it."""
    ctx: dict[str, Any] = {
        "filters": source.filters,
        "max_leads_per_poll": max(1, int(source.max_leads_per_poll or 100)),
    }
    if source.kind in (
        "brightdata_linkedin", "brightdata_glassdoor", "brightdata_keyword"
    ):
        from app.api.v1.api_credentials import get_user_secret

        ctx["api_key"] = await get_user_secret(
            db, source.user_id, "brightdata", "default"
        )
        # Allow a per-source dataset_id override via filters.
        if isinstance(source.filters, dict):
            ds = source.filters.get("dataset_id")
            if isinstance(ds, str) and ds.strip():
                ctx["dataset_id"] = ds.strip()
    return ctx


async def poll_source(
    db: AsyncSession, source: JobSource, *, quick: bool = False
) -> tuple[int, Optional[str]]:
    """Fetch + persist new leads for a single source. Returns
    (new_lead_count, error_message). Caller commits.

    `quick=True` (foreground "Poll now" requests) caps the Bright Data
    snapshot wait at ~20s so the HTTP request returns before any proxy
    timeout: a slow run parks as pending and this background worker
    finishes collecting it within the next tick."""
    from app.sources.brightdata import SnapshotPending

    if source.kind == "brightdata_keyword":
        return await _poll_keyword(db, source, quick=quick)

    try:
        ctx = await _build_ctx(db, source)
        if quick:
            ctx["snapshot_wait_seconds"] = 20
        raw_leads = await _adapter_fetch(source.kind, source.slug_or_url, ctx)
    except SnapshotPending as sp:
        # The paid run was triggered but isn't done collecting. Park the
        # snapshot_id on the source so the next attempt RESUMES it
        # instead of triggering (and paying for) a fresh run.
        # last_polled_at is deliberately NOT bumped — the source stays
        # "due", so the next poller tick (60s) picks collection back up.
        f = dict(source.filters or {})
        if f.get("pending_snapshot_id") != sp.snapshot_id:
            f["pending_since"] = _now().isoformat(timespec="seconds")
        f["pending_snapshot_id"] = sp.snapshot_id
        try:
            started = datetime.fromisoformat(f["pending_since"])
        except (KeyError, ValueError):
            started = _now()
        if _now() - started > PENDING_GIVE_UP:
            f.pop("pending_snapshot_id", None)
            f.pop("pending_since", None)
            source.filters = f
            flag_modified(source, "filters")
            source.last_polled_at = _now()
            msg = (
                f"Bright Data snapshot {sp.snapshot_id} still wasn't ready after "
                f"{int(PENDING_GIVE_UP.total_seconds() // 3600)}h — gave up. Check "
                "the run in the Bright Data dashboard, or try a smaller query."
            )
            source.last_error = msg
            return 0, msg
        source.filters = f
        flag_modified(source, "filters")
        # Not an error — the UI shows a "collecting" spinner off
        # pending_snapshot_id instead.
        source.last_error = None
        log.info(
            "source %s/%s snapshot pending: %s",
            source.kind, source.slug_or_url, sp.snapshot_id,
        )
        return 0, None
    except Exception as exc:  # noqa: BLE001
        # A parked snapshot that errors out (dead snapshot, auth change)
        # must not wedge the source forever — drop it so the next
        # scheduled poll triggers a fresh run.
        if isinstance(source.filters, dict) and source.filters.get(
            "pending_snapshot_id"
        ):
            f = dict(source.filters)
            f.pop("pending_snapshot_id", None)
            f.pop("pending_since", None)
            source.filters = f
            flag_modified(source, "filters")
        # Format a more actionable message for the most common failure
        # modes — httpx 4xx, transport errors, bot-gate interstitials.
        msg = str(exc)
        try:
            import httpx  # local import keeps adapters loosely coupled

            from app.sources._common import UpstreamGateError

            if isinstance(exc, UpstreamGateError):
                # Already actionable as-is; just keep it short for the
                # source row's last_error field.
                msg = str(exc)
            elif isinstance(exc, httpx.HTTPStatusError) and exc.response is not None:
                code = exc.response.status_code
                if code == 404:
                    msg = (
                        f"{source.kind} returned 404 for slug "
                        f"'{source.slug_or_url}'. Either the slug is wrong "
                        f"or that company isn't on {source.kind}."
                    )
                elif code in (401, 403):
                    msg = (
                        f"{source.kind} returned {code} for slug "
                        f"'{source.slug_or_url}' — feed appears private."
                    )
                elif code == 429:
                    msg = (
                        f"{source.kind} rate-limited us. Increase the "
                        "poll interval and try again later."
                    )
                elif 500 <= code < 600:
                    msg = (
                        f"{source.kind} returned {code} (server error). "
                        "The next scheduled poll will retry automatically."
                    )
            elif isinstance(exc, httpx.TimeoutException):
                msg = (
                    f"{source.kind} request timed out — the upstream is "
                    "slow or unreachable. The next scheduled poll will "
                    "retry automatically."
                )
            elif isinstance(exc, httpx.ConnectError):
                msg = (
                    f"{source.kind} connection failed — DNS, TLS, or "
                    "network blocked. Check the URL is correct."
                )
        except Exception:
            pass
        log.warning(
            "source %s/%s fetch failed: %s",
            source.kind,
            source.slug_or_url,
            msg,
        )
        # Append a JSONL line to /app/logs/source_errors.jsonl so the
        # Companion (and any external tail-able log scrape) can
        # diagnose failures without round-tripping through the API.
        try:
            from app.sources._errlog import log_source_error

            log_source_error(
                user_id=source.user_id,
                source_id=source.id,
                kind=source.kind,
                slug_or_url=source.slug_or_url,
                error_class=type(exc).__name__,
                error_message=str(exc),
            )
        except Exception:
            # Diagnostics must never break the poller.
            pass
        source.last_polled_at = _now()
        source.last_error = msg[:1000]
        return 0, msg

    # Successful fetch — clear any parked snapshot (it was collected).
    if isinstance(source.filters, dict) and source.filters.get(
        "pending_snapshot_id"
    ):
        f = dict(source.filters)
        f.pop("pending_snapshot_id", None)
        f.pop("pending_since", None)
        source.filters = f
        flag_modified(source, "filters")

    cap = max(1, int(source.max_leads_per_poll or 100))
    inserted, err, auto_dismissed = await _insert_leads(db, source, raw_leads, cap)
    if err is not None:
        return 0, err
    source.last_polled_at = _now()
    source.last_lead_count = inserted
    source.last_error = None
    _set_filters(source, last_auto_dismissed=auto_dismissed or None)
    return inserted, None


async def _insert_leads(
    db: AsyncSession,
    source: JobSource,
    raw_leads: list[dict[str, Any]],
    cap: int,
    existing: Optional[set] = None,
    stats: Optional[dict] = None,
) -> tuple[int, Optional[str], int]:
    """Dedupe + filter + insert up to `cap` new JobLead rows. Returns
    (inserted, error, auto_dismissed) — error only on a concurrent-insert
    race. Leads matching one of the user's auto-dismiss keyword filters
    are stored already dismissed (so dedupe keeps them from coming back)
    and don't count toward `cap`."""
    from app.skills.lead_filters import auto_dismiss_filters, compile_matcher

    try:
        # Compiled once per batch; each lead is then a few regex checks.
        auto_filters = [compile_matcher(f) for f in auto_dismiss_filters(source.user_id)]
    except Exception:  # pragma: no cover — a bad store must not block imports
        log.exception("Could not load auto-dismiss filters")
        auto_filters = []
    auto_dismissed = 0
    now = _now()
    expires = now + timedelta(hours=max(1, source.lead_ttl_hours))

    # Pre-fetch every external_id we already have for this source. Used to
    # dedupe in-Python so we never hit the unique constraint and have to
    # roll back mid-poll. Earlier versions caught IntegrityError per
    # insert and tried to recover by rolling back the session, which left
    # the async pool in a bad state and exploded with MissingGreenlet on
    # the next access.
    # `existing` lets a chunked caller (file import) fetch this once and
    # share it across chunks; it's updated in place.
    # Only THIS batch's ids are looked up (in chunks) — a long-lived source
    # has tens of thousands of stored leads, and loading every one of their
    # ids on each poll was most of the dedupe cost.
    if existing is None:
        batch_ids = list({
            (r.get("external_id") or "").strip()[:255]
            for r in raw_leads
            if (r.get("external_id") or "").strip()
        })
        existing = set()
        for i in range(0, len(batch_ids), 1000):
            existing.update(
                (
                    await db.execute(
                        select(JobLead.external_id).where(
                            JobLead.source_id == source.id,
                            JobLead.external_id.in_(batch_ids[i:i + 1000]),
                        )
                    )
                ).scalars().all()
            )
    existing_ext = existing

    inserted = 0
    for raw in raw_leads:
        if inserted >= cap:
            # Hit the per-poll cap. Remaining raws stay on upstream;
            # next poll will pick up whatever's still un-dedup'd.
            break
        # `stats` (optional) collects why leads were skipped; "_seen" holds
        # ids added during this import so repeats within it are told apart
        # from leads that were already on the source.
        why = _filter_reason(raw, source.filters)
        if why:
            if stats is not None:
                stats[f"filtered_{why}"] = stats.get(f"filtered_{why}", 0) + 1
            continue
        ext_id = (raw.get("external_id") or "").strip()
        title = (raw.get("title") or "").strip()
        if not ext_id or not title:
            if stats is not None:
                stats["missing_id_or_title"] = stats.get("missing_id_or_title", 0) + 1
            continue
        ext_id = ext_id[:255]
        if ext_id in existing_ext:
            if stats is not None:
                key = "repeat_in_import" if ext_id in stats.setdefault("_seen", set()) else "already_on_source"
                stats[key] = stats.get(key, 0) + 1
            continue
        existing_ext.add(ext_id)
        if stats is not None:
            stats.setdefault("_seen", set()).add(ext_id)
        dismiss = bool(auto_filters) and any(
            m({**raw, "title": title}) for m in auto_filters
        )
        db.add(
            JobLead(
                user_id=source.user_id,
                source_id=source.id,
                external_id=ext_id,
                title=title[:500],
                organization_name=(raw.get("organization_name") or None),
                location=(raw.get("location") or None),
                remote_policy=(raw.get("remote_policy") or None),
                source_url=(raw.get("source_url") or None),
                description_md=raw.get("description_md") or None,
                posted_at=raw.get("posted_at"),
                first_seen_at=now,
                expires_at=expires,
                state="dismissed" if dismiss else "new",
                raw_payload=raw.get("raw"),
            )
        )
        if dismiss:
            auto_dismissed += 1
        else:
            inserted += 1

    # Flush once so any unrelated FK / type errors surface here while we
    # still have a clean session (and the caller's commit can proceed).
    if inserted or auto_dismissed:
        try:
            await db.flush()
        except IntegrityError as exc:
            # Two concurrent polls can race — pre-fetch said "no row"
            # but the other tick committed before our flush. Rolling
            # back drops everything; the next tick will pick the rest
            # up so we just bail out gracefully.
            await db.rollback()
            log.info(
                "source %s/%s flush hit a race; deferring to next tick",
                source.kind,
                source.slug_or_url,
            )
            return 0, str(exc), 0
    if inserted:
        # Workflow step 2 (add to tracker) reacts to new leads.
        from app.skills.workflow import kick

        kick(source.user_id, "promote")
    return inserted, None, auto_dismissed


# ---- Bright Data keyword discovery: one run per row, imported as each lands --

ACTIVE_TICK_SECONDS = 15
# Triggers per tick. New runs are a single batched call; this only
# matters for runs started before batching (one trigger per row). A
# foreground "Poll now" never waits on a trigger.
TRIGGERS_PER_TICK = 3
# A trigger may be billed, so each one is sent AT MOST ONCE: no retries,
# and an entry interrupted mid-send (crash, restart) is marked failed
# rather than re-sent. Failures carry a verbose reason instead.
ERROR_CHARS = 1500
# Hard send-once guard: a run (source id + its started_at) may reach
# Bright Data at most once, ever. Recorded in memory and in the source's
# filters["sent_runs"] BEFORE the trigger call. If a run somehow comes
# back to the trigger step, it is never re-sent — it goes to
# "verifying" (adopt the snapshot that already exists) instead.
_SENT_RUNS: set[tuple[int, str]] = set()
# Runs the user stopped (source id, started_at). A poll that loaded the
# run before the stop landed drops it instead of saving it back.
STOPPED_RUNS: set[tuple[int, str]] = set()
SENT_RUNS_KEEP = 50
# When a trigger's outcome is unknown (connection error, timeout, 5xx, or
# the app died mid-send), the run isn't failed: Bright Data's snapshot
# list (free) is checked each tick for this long, and a snapshot that
# started anyway is adopted and collected like any other.
VERIFY_WINDOW = timedelta(hours=1)
# Snapshots created this long before our send are still considered ours
# (clock skew between us and Bright Data).
VERIFY_SKEW = timedelta(minutes=2)


def _run_of(source: JobSource) -> Optional[dict]:
    f = source.filters if isinstance(source.filters, dict) else {}
    run = f.get("run")
    return run if isinstance(run, dict) else None


def _set_filters(source: JobSource, **changes) -> None:
    """Write filters keys and FORCE the save. The run dict is edited in
    place (entry status, snapshot id), and those nested edits also land
    in SQLAlchemy's committed copy — so a plain reassignment compares
    equal and nothing is written. That silently dropped the "sending" /
    snapshot-id writes and re-triggered (and re-billed) the same run
    every tick. Deep copy + flag_modified makes every write stick."""
    import copy

    f = copy.deepcopy(dict(source.filters or {}))
    for k, v in changes.items():
        if v is None:
            f.pop(k, None)
        else:
            f[k] = copy.deepcopy(v)
    source.filters = f
    if hasattr(source, "_sa_instance_state"):  # plain objects in tests
        flag_modified(source, "filters")


async def _verify_unconfirmed(run: dict, s: dict, api_key: str, dataset_id) -> None:
    """One verification step for an entry whose trigger outcome is
    unknown: adopt a snapshot Bright Data started at/after our send, or
    fail once VERIFY_WINDOW passes with no such snapshot. Read-only."""
    from app.sources import brightdata as bd

    try:
        sent = datetime.fromisoformat(s.get("sent_at") or "")
    except ValueError:
        sent = _now()
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    # Original reason minus its "not retried" sentence (said again below);
    # the [trigger: …] request context is kept.
    why = (s.get("error") or "Trigger outcome unknown.").replace(
        " Not retried automatically (each trigger may be billed).", ""
    )
    taken = {x.get("id") for x in run["snapshots"] if x.get("id")}
    lookup_err = None
    try:
        found = [
            f for f in await bd.find_snapshots_since(api_key, dataset_id, sent - VERIFY_SKEW)
            if f["id"] not in taken
        ]
    except Exception as exc:  # noqa: BLE001 — free call; try again next tick
        found, lookup_err = [], f"{type(exc).__name__}: {str(exc).strip() or 'no detail'}"
    if found:
        snap = found[0]
        s["id"] = snap["id"]
        s["status"] = "starting"
        s["adopted"] = True
        s["error"] = None
        s["note"] = (
            f"{why} — but Bright Data did start snapshot {snap['id']} "
            f"(created {snap['created'].isoformat(timespec='seconds')}); collecting it."
        )[:ERROR_CHARS]
        log.info("keyword run: adopted snapshot %s after unconfirmed trigger", snap["id"])
        return
    if _now() - sent < VERIFY_WINDOW:
        s["note"] = (
            "Checking with Bright Data whether this search started"
            + (f" (last check failed: {lookup_err})" if lookup_err else "")
            + "…"
        )
        return
    s["status"] = "failed"
    s["error"] = (
        f"{why} Bright Data lists no snapshot for this dataset created since "
        f"{(sent - VERIFY_SKEW).isoformat(timespec='seconds')} "
        f"(checked for {int(VERIFY_WINDOW.total_seconds() // 60)} min), so the search did "
        "not start and nothing should have been charged. Not re-sent automatically — "
        "run the import again when ready."
        + (f" Last lookup error: {lookup_err}." if lookup_err else "")
    )[:ERROR_CHARS]


async def _poll_keyword(
    db: AsyncSession, source: JobSource, *, quick: bool = False
) -> tuple[int, Optional[str]]:
    """Advance a saved keyword query by one step. No active run → queue
    ONE Bright Data snapshot covering every row (sent by the trigger
    step). Active run → check the snapshot's status and import it when
    ready. Never blocks waiting on Bright Data; the poller ticks every
    15s while a run is active and the source row shows progress
    (filters["run"]). Returns (leads inserted this step, error)."""
    from app.sources import brightdata as bd
    from app.sources.brightdata import SnapshotPending

    ctx = await _build_ctx(db, source)
    api_key = ctx.get("api_key")
    if not api_key:
        msg = "Bright Data API key required. Add one on Settings → API Keys (Bright Data)."
        source.last_polled_at = _now()
        source.last_error = msg
        return 0, msg
    cap = max(1, int(source.max_leads_per_poll or 100))
    run = _run_of(source)
    if run is not None and (source.id, str(run.get("started_at"))) in STOPPED_RUNS:
        _set_filters(source, run=None)
        return 0, None
    f = source.filters if isinstance(source.filters, dict) else {}

    if run is None and f.get("pending_snapshot_id"):
        # Run started by the previous single-snapshot implementation —
        # adopt it instead of paying for a new one.
        run = {
            "started_at": f.get("pending_since") or _now().isoformat(timespec="seconds"),
            "inserted": 0,
            "snapshots": [{"id": f["pending_snapshot_id"], "label": "all searches",
                           "status": "running", "leads": 0, "error": None}],
        }
        _set_filters(source, pending_snapshot_id=None, pending_since=None)

    if run is None:
        rows = bd.keyword_run_rows(source.filters)
        if not rows:
            msg = "No keyword rows saved on this source — add rows or upload the input CSV."
            source.last_polled_at = _now()
            source.last_error = msg
            return 0, msg
        # All rows go to Bright Data as ONE call (one snapshot): a job
        # that several searches match is collected — and billed — once,
        # instead of once per search. The entry starts "queued"; the
        # trigger step below sends it.
        snaps = [{"id": None, "label": f"{len(rows)} search{'es' if len(rows) != 1 else ''} · one Bright Data call",
                  "rows": rows, "searches": [bd.keyword_row_label(r) for r in rows],
                  "status": "queued", "attempts": 0, "leads": 0, "error": None}]
        run = {"started_at": _now().isoformat(timespec="seconds"),
               "inserted": 0, "snapshots": snaps}
        log.info("source %s keyword run: %d searches queued as one call", source.id, len(rows))

    # --- Trigger step: send queued entries, each AT MOST ONCE ----------
    by_label = {bd.keyword_row_label(r): r for r in bd.keyword_run_rows(source.filters)}
    budget = 0 if quick else TRIGGERS_PER_TICK
    for s in run["snapshots"]:
        if s.get("id"):
            continue
        if s["status"] == "sending":
            # The app stopped mid-trigger: outcome unknown. Never re-send —
            # look for the snapshot instead.
            s["status"] = "verifying"
            s.setdefault("sent_at", _now().isoformat(timespec="seconds"))
            s["error"] = "The app was interrupted while sending this search to Bright Data."
        if s["status"] == "retry":
            # Left by the short-lived auto-retry build: never re-send.
            s["status"] = "failed"
            s["error"] = (
                f"{s.get('error') or 'Trigger failed'} (not re-sent: automatic retries are off)"
            )[:ERROR_CHARS]
            continue
        if s["status"] == "verifying":
            await _verify_unconfirmed(run, s, api_key, ctx.get("dataset_id"))
            continue
        if s["status"] != "queued" or budget <= 0:
            continue
        # Batched entry carries its rows; entries from older per-row
        # runs carry one row (or are matched back by label).
        batch = s.get("rows") or (
            [s.get("row") or by_label.get(s["label"])] if (s.get("row") or s["label"] in by_label) else []
        )
        if not batch:
            s["status"], s["error"] = "failed", "Search row no longer on this source — not sent."
            continue
        if (source.id, str(run.get("started_at"))) in STOPPED_RUNS:
            break
        budget -= 1
        run_key = f"{run.get('started_at')}#{run['snapshots'].index(s)}"
        sent_runs = list((source.filters or {}).get("sent_runs") or [])
        try:
            run_start = datetime.fromisoformat(str(run.get("started_at")))
            if run_start.tzinfo is None:
                run_start = run_start.replace(tzinfo=timezone.utc)
            run_age = _now() - run_start
        except ValueError:
            run_age = timedelta(0)
        # A fresh run is sent within a tick or two of the button press. A
        # still-"queued" entry on an older run is one whose send was never
        # recorded (the pre-fix save bug) — it may already be running at
        # Bright Data many times over, so it is not sent again either.
        stale_queued = run_age > timedelta(minutes=5)
        if (
            (source.id, run_key) in _SENT_RUNS
            or run_key in sent_runs
            or s.get("attempts")
            or stale_queued
        ):
            # Already sent once — NEVER again. Look for the snapshot instead.
            log.error(
                "source %s keyword run %s reached the trigger step again — NOT re-sending",
                source.id, run_key,
            )
            s["status"] = "verifying"
            s.setdefault("sent_at", _now().isoformat(timespec="seconds"))
            s["error"] = "This search was already sent to Bright Data once; it is never re-sent."
            _set_filters(source, run=run)
            if db is not None:
                await db.commit()
            continue
        # Persist "sending" + the send-once record BEFORE the call: if the
        # process dies mid-call the next tick verifies instead of re-sending.
        _SENT_RUNS.add((source.id, run_key))
        s["status"], s["attempts"] = "sending", 1
        s["sent_at"] = _now().isoformat(timespec="seconds")
        _set_filters(source, run=run, sent_runs=(sent_runs + [run_key])[-SENT_RUNS_KEEP:])
        if db is not None:
            await db.commit()
        try:
            s["id"] = await bd.trigger_keyword_rows(
                api_key, batch, dataset_id=ctx.get("dataset_id"), limit=cap
            )
            s["status"], s["error"] = "starting", None
        except bd.TriggerUnconfirmed as exc:
            # Bright Data may have started it anyway — find out (free)
            # rather than fail or re-send.
            s["status"] = "verifying"
            s["error"] = str(exc)[:ERROR_CHARS]
            log.warning("source %s keyword trigger unconfirmed; verifying: %s", source.id, s["error"])
        except Exception as exc:  # noqa: BLE001 — recorded on the run, never retried
            s["status"] = "failed"
            s["error"] = (str(exc).strip() or type(exc).__name__)[:ERROR_CHARS]
            log.warning("source %s keyword trigger failed (not retried): %s", source.id, s["error"])
        # Save the snapshot id (or the failure) right away.
        _set_filters(source, run=run)
        if db is not None:
            await db.commit()

    inserted_now = 0
    try:
        started = datetime.fromisoformat(run["started_at"])
    except (KeyError, ValueError):
        started = _now()
    timed_out = _now() - started > PENDING_GIVE_UP

    for s in run["snapshots"]:
        if s["status"] in ("imported", "failed") or not s.get("id"):
            continue
        if timed_out:
            s["status"] = "failed"
            s["error"] = f"not ready after {int(PENDING_GIVE_UP.total_seconds() // 3600)}h"
            continue
        try:
            status = await bd.snapshot_status(api_key, s["id"])
        except Exception as exc:  # noqa: BLE001 — transient; retry next tick
            # Status checks are free, so this one IS retried next tick.
            s["error"] = (
                f"Progress check for snapshot {s['id']} failed "
                f"({type(exc).__name__}: {str(exc).strip() or 'no detail'}) — checking again shortly."
            )[:ERROR_CHARS]
            continue
        if status in ("failed", "canceled"):
            s["status"] = "failed"
            s["error"] = f"Bright Data reported the run {status}"
            continue
        if status != "ready":
            s["status"] = status
            continue
        try:
            leads = await bd.download_keyword_snapshot(api_key, s["id"])
        except SnapshotPending:
            s["status"] = "ready"  # packaging; download next tick
            continue
        except Exception as exc:  # noqa: BLE001
            s["status"] = "failed"
            s["error"] = (
                f"Bright Data finished snapshot {s['id']} but downloading it failed "
                f"({type(exc).__name__}: {str(exc).strip() or 'no detail'}). The results are "
                "already paid for — download them from Bright Data's dashboard using that "
                "snapshot id rather than re-running the import."
            )[:ERROR_CHARS]
            continue
        room = cap - int(run.get("inserted") or 0)
        n = auto = 0
        if room > 0:
            n, err, auto = await _insert_leads(db, source, leads, room)
            if err is not None:
                return inserted_now, None  # race with another poll — retry next tick
        s["status"] = "imported"
        s["leads"] = n
        s["auto_dismissed"] = auto
        s["found"] = len(leads)
        run["auto_dismissed"] = int(run.get("auto_dismissed") or 0) + auto
        s["error"] = None if room > 0 else "skipped — run reached the Top # cap"
        run["inserted"] = int(run.get("inserted") or 0) + n
        inserted_now += n

    done = all(s["status"] in ("imported", "failed") for s in run["snapshots"])
    if not done:
        _set_filters(source, run=run)
        source.last_error = None
        return inserted_now, None

    failed = [s for s in run["snapshots"] if s["status"] == "failed"]
    _set_filters(source, run=None, last_run={
        "finished_at": _now().isoformat(timespec="seconds"),
        "started_at": run["started_at"],
        "searches": len(run["snapshots"]),
        "failed": len(failed),
        "leads": run["inserted"],
        "auto_dismissed": int(run.get("auto_dismissed") or 0),
    })
    source.last_polled_at = _now()
    source.last_lead_count = run["inserted"]
    if failed and len(failed) == len(run["snapshots"]):
        source.last_error = (
            f"Import failed — {failed[0]['error']}" if len(failed) == 1
            else f"All {len(failed)} searches failed — "
            + " | ".join(f"{s['label']}: {s['error']}" for s in failed[:5])
        )[:3000]
        return inserted_now, source.last_error
    # Partial failures are shown on the source row, not raised.
    source.last_error = (
        f"{len(failed)} of {len(run['snapshots'])} searches failed — "
        + " | ".join(f"{s['label']}: {s['error']}" for s in failed[:5])
    )[:3000] if failed else None
    return inserted_now, None


async def _expire_old_leads(db: AsyncSession) -> int:
    """Flip `state=new` leads whose `expires_at` has passed to `expired`."""
    now = _now()
    result = await db.execute(
        update(JobLead)
        .where(JobLead.state == "new", JobLead.expires_at < now)
        .values(state="expired")
    )
    return result.rowcount or 0


async def _due_sources(db: AsyncSession) -> list[JobSource]:
    """Sources that should be polled this tick: enabled, not soft-deleted,
    and either never polled or polled longer ago than their interval.

    MySQL DATETIME columns deserialize as naive datetimes via SQLAlchemy
    even when we wrote tz-aware ones in. We normalize to UTC before
    comparing against `now` (which is tz-aware) so the subtraction
    doesn't raise."""
    now = _now()
    rows = (
        await db.execute(
            select(JobSource).where(JobSource.deleted_at.is_(None))
        )
    ).scalars().all()
    due: list[JobSource] = []
    for s in rows:
        # A parked Bright Data snapshot is collected on the very next
        # tick regardless of schedule — and even when the source is
        # disabled, since a manual "Import now" started it and the run
        # is already paid for.
        if isinstance(s.filters, dict) and (
            s.filters.get("pending_snapshot_id") or isinstance(s.filters.get("run"), dict)
        ):
            due.append(s)
            continue
        if not s.enabled:
            continue
        if s.last_polled_at is None:
            due.append(s)
            continue
        last_polled = s.last_polled_at
        if last_polled.tzinfo is None:
            last_polled = last_polled.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(hours=max(1, s.poll_interval_hours))
        if last_polled < cutoff:
            due.append(s)
    return due


EXPIRE_EVERY = timedelta(minutes=10)
_last_expire: Optional[datetime] = None


async def _tick() -> bool:
    """One poller pass. Returns True when a Bright Data keyword run is
    still in flight, so the caller ticks faster until it finishes.

    Each step gets its own short transaction: the lead-expiry UPDATE
    commits on its own (it used to keep its row locks on every `new` lead
    for the whole tick — across every source's HTTP fetch — so dismissing
    or promoting a lead in the UI could block for minutes), and every
    source is polled and committed in its own session."""
    global _last_expire
    active = False
    now = _now()
    if _last_expire is None or now - _last_expire >= EXPIRE_EVERY:
        _last_expire = now
        try:
            async with SessionLocal() as db:
                expired = await _expire_old_leads(db)
                await db.commit()
            if expired:
                log.info("Expired %d stale leads", expired)
        except Exception:
            log.exception("Lead expiry failed")
    try:
        async with SessionLocal() as db:
            due_ids = [s.id for s in await _due_sources(db)]
    except Exception:
        log.exception("Source poll tick failed")
        return False
    for source_id in due_ids:
        async with SessionLocal() as db:
            try:
                source = await db.get(JobSource, source_id)
                if source is None:
                    continue
                count, err = await poll_source(db, source)
                if _run_of(source) is not None:
                    active = True
                await db.commit()
            except Exception:
                log.exception("Source poll failed for source %s", source_id)
                await db.rollback()
                continue
            if err is not None:
                log.info(
                    "source %s/%s poll error: %s",
                    source.kind,
                    source.slug_or_url,
                    err,
                )
            else:
                log.info(
                    "source %s/%s polled — %d new leads",
                    source.kind,
                    source.slug_or_url,
                    count,
                )
    return active


async def run_forever() -> None:
    """Long-running worker. Started in app.main lifespan."""
    log.info("Source poller starting (tick=%ds)", POLL_TICK_SECONDS)
    while True:
        active = False
        try:
            active = await _tick()
        except Exception:
            log.exception("Source poller tick crashed; continuing")
        await asyncio.sleep(ACTIVE_TICK_SECONDS if active else POLL_TICK_SECONDS)


__all__ = ["run_forever", "poll_source"]
