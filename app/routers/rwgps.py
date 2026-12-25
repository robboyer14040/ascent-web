"""
routers/rwgps.py — Ride with GPS OAuth link, activity sync and webhook.

Configuration (environment):
  RWGPS_CLIENT_ID, RWGPS_CLIENT_SECRET  OAuth app from ridewithgps.com/api/api_clients
  RWGPS_API_KEY                         the API client's key (sent as x-rwgps-api-key)
  RWGPS_API_SECRET                      signs webhooks (x-rwgps-signature)
  RWGPS_REDIRECT_URI                    optional; defaults to <host>/rwgps/callback
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
from typing import Callable

import httpx
from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from app.auth import get_session_user_id, require_user
from app import rwgps_importer

router    = APIRouter()
db_getter: Callable = None
templates = None
log       = logging.getLogger(__name__)

AUTHORIZE_URL = rwgps_importer.RWGPS_BASE + "/oauth/authorize"
TOKEN_URL     = rwgps_importer.RWGPS_BASE + "/oauth/token.json"
REVOKE_URL    = rwgps_importer.RWGPS_BASE + "/oauth/revoke.json"

SCHEDULED_SYNC_INTERVAL_S = 6 * 3600   # backup for missed webhooks (RWGPS never retries)


def is_configured() -> bool:
    return bool(os.environ.get("RWGPS_CLIENT_ID") and os.environ.get("RWGPS_CLIENT_SECRET"))


def _callback_uri(request: Request) -> str:
    return (os.environ.get("RWGPS_REDIRECT_URI")
            or str(request.base_url).rstrip("/") + "/rwgps/callback")


def link_status(user_id: int) -> dict:
    """What the Settings and Sync pages show about the user's RWGPS link."""
    db     = db_getter()
    tokens = db.get_user_rwgps_tokens(user_id)
    user   = db.get_user(user_id) or {}
    return {"configured": is_configured(),
            "connected":  bool(tokens.get("access_token")),
            "name":       tokens.get("name") or "",
            "last_sync":  user.get("rwgps_sync_cursor")}


# ── OAuth ─────────────────────────────────────────────────────────────────────

@router.get("/connect")
async def rwgps_connect(request: Request):
    uid = get_session_user_id(request)
    if uid is None:
        return RedirectResponse("/login?next=/settings", status_code=303)
    if not is_configured():
        return templates.TemplateResponse(request, "error.html", {"request": request,
            "message": "Ride with GPS is not configured on this server. "
                       "Set RWGPS_CLIENT_ID and RWGPS_CLIENT_SECRET."})
    from urllib.parse import urlencode
    params = {"client_id": os.environ["RWGPS_CLIENT_ID"], "response_type": "code",
              "redirect_uri": _callback_uri(request)}
    return RedirectResponse(f"{AUTHORIZE_URL}?{urlencode(params)}")


@router.get("/callback", response_class=HTMLResponse)
async def rwgps_callback(request: Request, code: str = Query(None), error: str = Query(None)):
    if error or not code:
        return templates.TemplateResponse(request, "error.html", {"request": request,
            "message": f"Ride with GPS authorization failed: {error or 'no code'}"})
    uid = get_session_user_id(request)
    if uid is None:
        return RedirectResponse("/login?next=/settings", status_code=303)
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.post(TOKEN_URL, json={
            "grant_type":    "authorization_code",
            "code":          code,
            "client_id":     os.environ.get("RWGPS_CLIENT_ID", ""),
            "client_secret": os.environ.get("RWGPS_CLIENT_SECRET", ""),
            "redirect_uri":  _callback_uri(request),
        })
        if resp.status_code != 200:
            return templates.TemplateResponse(request, "error.html", {"request": request,
                "message": f"Ride with GPS token exchange failed: {resp.text[:300]}"})
        data   = resp.json()
        tokens = {"access_token": data["access_token"], "user_id": data.get("user_id")}
        # Name for display; harmless if it fails.
        try:
            me = await client.get(rwgps_importer.RWGPS_API + "/users/current.json",
                                  headers=rwgps_importer.api_headers(tokens["access_token"]))
            if me.status_code == 200:
                u = me.json().get("user") or {}
                tokens["name"] = u.get("name") or u.get("display_name") or ""
                tokens["user_id"] = tokens["user_id"] or u.get("id")
        except httpx.HTTPError:
            pass
    db = db_getter()
    other = db.get_user_by_rwgps_user_id(tokens["user_id"]) if tokens.get("user_id") else None
    if other and other["id"] != uid:
        return templates.TemplateResponse(request, "error.html", {"request": request,
            "message": "That Ride with GPS account is already linked to another Ascent user."})
    db.set_user_rwgps(uid, tokens)
    db.set_rwgps_sync_cursor(uid, None)   # first sync after connecting is a full one
    # The Sync page starts the first (full) import when it sees ?rwgps=connected.
    return RedirectResponse("/strava/sync?rwgps=connected", status_code=303)


@router.get("/disconnect")
async def rwgps_disconnect(request: Request, next: str = Query("/settings")):
    """Remove the link. Imported activities stay in Ascent."""
    uid    = require_user(request)
    db     = db_getter()
    tokens = db.get_user_rwgps_tokens(uid)
    if tokens.get("access_token"):
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                await client.post(REVOKE_URL, json={
                    "client_id":     os.environ.get("RWGPS_CLIENT_ID", ""),
                    "client_secret": os.environ.get("RWGPS_CLIENT_SECRET", ""),
                    "token":         tokens["access_token"]})
        except httpx.HTTPError:
            pass  # revoking is courtesy; the local link is removed regardless
    db.set_user_rwgps(uid, None)
    return RedirectResponse(next if next.startswith("/") and not next.startswith("//") else "/settings",
                            status_code=303)


@router.get("/status")
async def rwgps_status(request: Request):
    uid = require_user(request)
    return link_status(uid)


# ── Sync ──────────────────────────────────────────────────────────────────────

@router.get("/run-sync")
async def run_sync(request: Request, mode: str = Query("changes")):
    """Server-Sent Events. mode: changes (since the last sync) | full."""
    uid = get_session_user_id(request)
    if uid is None:
        async def no_session():
            yield 'data: {"type":"error","msg":"Session expired — reload the page and sign in again"}\n\n'
        return StreamingResponse(no_session(), media_type="text/event-stream")

    async def event_stream():
        try:
            async for ev in rwgps_importer.sync(db_getter(), uid, full=(mode == "full")):
                yield f"data: {json.dumps(ev)}\n\n"
                await asyncio.sleep(0)
        except Exception as e:
            yield f'data: {json.dumps({"type": "error", "msg": str(e)})}\n\n'
            yield f'data: {json.dumps({"type": "done", "msg": "Sync stopped", "imported": 0, "skipped": 0})}\n\n'

    return StreamingResponse(event_stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


# ── Webhook ───────────────────────────────────────────────────────────────────

def signature_ok(raw_body: bytes, signature: str) -> bool:
    secret = os.environ.get("RWGPS_API_SECRET", "")
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


@router.post("/webhook")
async def rwgps_webhook(request: Request, background: BackgroundTasks):
    """RWGPS needs a 200 within a second and never retries, so the work runs
    after the response: one sync per user named in the batch, which also
    recovers anything an earlier lost webhook missed."""
    raw = await request.body()
    if not signature_ok(raw, request.headers.get("x-rwgps-signature", "")):
        return JSONResponse({"error": "bad signature"}, status_code=401)
    try:
        notes = json.loads(raw).get("notifications") or []
    except (ValueError, AttributeError):
        return JSONResponse({"error": "bad body"}, status_code=400)

    db = db_getter()
    to_sync = set()
    for n in notes:
        user = db.get_user_by_rwgps_user_id(n.get("user_id")) if n.get("user_id") else None
        if not user:
            continue
        if n.get("item_type") == "authorization" and n.get("action") == "deleted":
            # The user disconnected Ascent on RWGPS. Activities stay.
            db.set_user_rwgps(user["id"], None)
            to_sync.discard(user["id"])
        elif n.get("item_type") == "trip":
            to_sync.add(user["id"])
    for uid in to_sync:
        background.add_task(rwgps_importer.sync_quietly, db, uid)
    return {"status": "ok"}


# ── Scheduled backup sync ─────────────────────────────────────────────────────

async def scheduled_sync_loop(get_db: Callable) -> None:
    """Every few hours, sync every linked user — catches webhooks RWGPS lost."""
    while True:
        await asyncio.sleep(SCHEDULED_SYNC_INTERVAL_S)
        try:
            db  = get_db()
            ids = [r[0] for r in db._con.execute(
                "SELECT id FROM users WHERE rwgps_tokens_json IS NOT NULL").fetchall()]
        except Exception as e:
            log.warning(f"[rwgps] scheduled sync: cannot list users: {e}")
            continue
        for uid in ids:
            try:
                await rwgps_importer.sync_quietly(db, uid)
            except Exception as e:
                log.warning(f"[rwgps] scheduled sync failed for user {uid}: {e}")
