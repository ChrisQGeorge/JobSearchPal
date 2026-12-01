"""Per-run diagnostic log for auto-apply — the thing to send when a run
misbehaves.

One JSON-lines file per run in the uploads volume
(/app/uploads/autoapply-logs/run-<id>.jsonl), downloadable from the Auto
Apply page. It records what the step log on the page doesn't: the MCP
servers the CLI connected to (or failed to), every tool call with its
result and duration, browser-container calls, recordings, CLI stderr and
the final result event. Key lines are mirrored to the API's docker log
("auto-apply run N: …").

Secrets: stored passwords / TOTP codes never pass through here — and any
value typed via the vault is registered with `add_secret` so it is scrubbed
from every line anyway (e.g. if a page snapshot echoed it back).
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("app.autoapply")

LOG_DIR = Path(os.environ.get("JSP_AUTOAPPLY_LOG_DIR", "/app/uploads/autoapply-logs"))
MAX_FIELD = 4000
MAX_FILE_BYTES = 25 * 1024 * 1024

# The run whose work is in progress in this task (agent tool calls, browser calls).
RUN_ID: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("autoapply_run_id", default=None)

_SECRETS: dict[int, set[str]] = {}
_MIRROR = {"run_start", "run_end", "mcp_servers", "cli_error", "browser_error", "tool_error", "error"}


def path_for(run_id: int) -> Path:
    return LOG_DIR / f"run-{run_id}.jsonl"


def add_secret(run_id: Optional[int], value: Optional[str]) -> None:
    if run_id is not None and value and len(value) >= 4:
        _SECRETS.setdefault(run_id, set()).add(value)


def scrub(run_id: Optional[int], obj: Any) -> Any:
    """Replace any secret typed during this run inside strings (recursively)."""
    secrets_ = _SECRETS.get(run_id if run_id is not None else RUN_ID.get() or -1)
    if not secrets_:
        return obj
    if isinstance(obj, str):
        for s in secrets_:
            obj = obj.replace(s, "***")
        return obj
    if isinstance(obj, dict):
        return {k: scrub(run_id, v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(run_id, v) for v in obj]
    return obj


def forget(run_id: int) -> None:
    _SECRETS.pop(run_id, None)


def _clip(v: Any) -> Any:
    if isinstance(v, str):
        return v if len(v) <= MAX_FIELD else v[:MAX_FIELD] + f"…[+{len(v) - MAX_FIELD} chars]"
    if isinstance(v, dict):
        return {k: _clip(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clip(x) for x in v[:200]]
    return v


def event(run_id: Optional[int], kind: str, /, **data: Any) -> None:
    """Append one line. Never raises — logging must not break a run."""
    if run_id is None:
        run_id = RUN_ID.get()
    if run_id is None:
        return
    try:
        line = json.dumps(
            {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **_clip(data), "kind": kind},
            default=str,
            ensure_ascii=False,
        )
        for s in _SECRETS.get(run_id, ()):
            line = line.replace(s, "***")
        p = path_for(run_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        if p.exists() and p.stat().st_size > MAX_FILE_BYTES:
            return
        with p.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        if kind in _MIRROR:
            msg = line if len(line) < 1500 else line[:1500] + "…"
            (log.warning if "error" in kind else log.info)("auto-apply run %s: %s", run_id, msg)
    except Exception:  # pragma: no cover
        log.exception("auto-apply log write failed (run %s)", run_id)


def read(run_id: int) -> Optional[str]:
    p = path_for(run_id)
    try:
        return p.read_text("utf-8")
    except OSError:
        return None


class timer:
    """`with timer() as t: …; t.ms` — elapsed milliseconds."""

    def __enter__(self):
        self._t = time.monotonic()
        self.ms = 0
        return self

    def __exit__(self, *exc):
        self.ms = int((time.monotonic() - self._t) * 1000)
        return False
