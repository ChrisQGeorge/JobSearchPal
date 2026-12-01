"""Live view of the auto-apply browser, served by the API itself.

Caddy routes /browser-view/* straight here (no forward_auth). Every request
— the noVNC page, its assets and the VNC websocket — must carry a normal
app session cookie; then it is relayed to noVNC (websockify) in the
`browser` container. Doing the auth + websocket relay here (instead of a
Caddy forward_auth sub-request) keeps it debuggable: every refused or
failed connection is logged as "browser-view: …" in `docker logs jsp-api`.
"""
from __future__ import annotations

import asyncio
import logging
import os

import httpx
from fastapi import APIRouter, Request, Response, WebSocket

from app.core.config import settings
from app.core.security import decode_access_token

log = logging.getLogger(__name__)
router = APIRouter(tags=["browser-view"])

BROWSER_HOST = os.environ.get("BROWSER_HOST", "browser")
NOVNC = f"{BROWSER_HOST}:6080"


def _authed(cookies) -> bool:
    token = cookies.get(settings.COOKIE_NAME)
    payload = decode_access_token(token) if token else None
    return bool(payload and "sub" in payload and not payload.get("purpose"))


@router.websocket("/browser-view/websockify")
async def view_socket(ws: WebSocket) -> None:
    if not _authed(ws.cookies):
        log.warning("browser-view: websocket refused — no valid session cookie")
        await ws.close(code=4401)
        return
    import websockets

    wanted = ws.scope.get("subprotocols") or []
    sub = "binary" if "binary" in wanted else None
    try:
        upstream = await websockets.connect(
            f"ws://{NOVNC}/websockify",
            subprotocols=["binary"] if sub else None,
            max_size=None,
            open_timeout=10,
            ping_interval=None,
        )
    except Exception as exc:
        log.warning("browser-view: can't reach noVNC at ws://%s/websockify: %s: %s", NOVNC, type(exc).__name__, exc)
        await ws.close(code=1011)
        return
    await ws.accept(subprotocol=sub)
    log.info("browser-view: live view connected")

    async def client_to_upstream() -> None:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            data = msg.get("bytes")
            if data is None:
                data = msg.get("text")
            if data is not None:
                await upstream.send(data)

    async def upstream_to_client() -> None:
        async for m in upstream:
            if isinstance(m, bytes):
                await ws.send_bytes(m)
            else:
                await ws.send_text(m)

    tasks = [asyncio.create_task(client_to_upstream()), asyncio.create_task(upstream_to_client())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in done:
            if t.exception() is not None and not isinstance(t.exception(), asyncio.CancelledError):
                log.info("browser-view: relay ended: %s: %s", type(t.exception()).__name__, t.exception())
    finally:
        for t in tasks:
            t.cancel()
        await upstream.close()
        try:
            await ws.close()
        except Exception:
            pass
        log.info("browser-view: live view disconnected")


@router.get("/browser-view/{path:path}")
async def view_files(path: str, request: Request) -> Response:
    """noVNC's page and assets (vnc.html, js, css, images)."""
    if not _authed(request.cookies):
        log.warning("browser-view: %s refused — no valid session cookie", path or "/")
        return Response("Log in to JobSearchPal to see the auto-apply browser.", status_code=401)
    url = f"http://{NOVNC}/{path}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(url, params=dict(request.query_params))
    except httpx.HTTPError as exc:
        log.warning("browser-view: can't reach noVNC at %s: %s: %s", url, type(exc).__name__, exc)
        return Response(
            f"The auto-apply browser isn't reachable ({type(exc).__name__}). Is the browser container running?",
            status_code=502,
        )
    headers = {}
    if r.headers.get("content-type"):
        headers["content-type"] = r.headers["content-type"]
    headers["cache-control"] = "no-store"
    return Response(content=r.content, status_code=r.status_code, headers=headers)
