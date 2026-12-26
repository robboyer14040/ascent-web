"""
rwgps_importer.py — Imports Ride with GPS activities ("trips") into the Ascent DB.

Unlike Strava, RWGPS sets no fixed rate limits, so each new activity is imported
complete during sync: its original FIT file is downloaded and parsed with the same
code as a FIT upload, and its photos are copied in. A short pause between requests
keeps the load polite, and a 429 is backed off.

Changes come from RWGPS's sync endpoint: every trip created, updated or deleted
since a stored cursor (meta.rwgps_datetime). A full sync is the same call with
since=1970-01-01.

Cross-source rules:
  - A trip that matches an activity already in Ascent (usually from Strava) is
    linked — the activity gains rwgps_trip_id — instead of imported again.
  - A trip deleted on RWGPS deletes the Ascent activity only when it is not also
    on Strava; otherwise only the RWGPS link is removed.
"""

import asyncio
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Optional

import httpx

from app.db import find_link_candidate

RWGPS_BASE = "https://ridewithgps.com"
RWGPS_API  = RWGPS_BASE + "/api/v1"

REQUEST_DELAY_S = 0.5     # pause between downloads during a sync
MAX_429_RETRIES = 3

M_TO_MI    = 0.000621371
M_TO_FT    = 3.28084
KMH_TO_MPH = 0.621371

# RWGPS activity_type → Ascent (Strava-style) sport type. Anything unlisted
# falls back to the sport in the FIT file.
ACTIVITY_TYPES = {
    "cycling:generic":  "Ride",
    "cycling:road":     "Ride",
    "cycling:commute":  "Ride",
    "cycling:gravel":   "GravelRide",
    "cycling:mountain": "MountainBikeRide",
    "running:generic":  "Run",
    "walking:generic":  "Walk",
    "walking:hiking":   "Hike",
    "swimming:generic": "Swim",
}


class RwgpsAuthError(Exception):
    """The stored token was refused — the user must reconnect."""


def api_headers(token: str) -> dict:
    h = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    key = os.environ.get("RWGPS_API_KEY")
    if key:
        h["x-rwgps-api-key"] = key
    return h


async def _get(client: httpx.AsyncClient, url: str, token: str, params=None) -> httpx.Response:
    """GET with the user's token; backs off on 429, raises RwgpsAuthError on 401."""
    for attempt in range(MAX_429_RETRIES + 1):
        resp = await client.get(url, headers=api_headers(token), params=params)
        if resp.status_code == 401:
            raise RwgpsAuthError("Ride with GPS refused the token — reconnect Ride with GPS")
        if resp.status_code != 429 or attempt == MAX_429_RETRIES:
            return resp
        try:
            wait = float(resp.headers.get("Retry-After", ""))
        except ValueError:
            wait = 30.0 * (attempt + 1)
        await asyncio.sleep(wait)
    return resp


def _start_and_offset(departed_at: Optional[str]) -> tuple:
    """'2025-04-05T08:00:00-07:00' → (unix seconds, UTC offset in seconds)."""
    if not departed_at:
        return None, 0
    try:
        dt = datetime.fromisoformat(departed_at.replace("Z", "+00:00"))
    except ValueError:
        return None, 0
    off = dt.utcoffset()
    return int(dt.timestamp()), int(off.total_seconds()) if off else 0


def ride_day(unix: Optional[int], offset_s: int = 0) -> str:
    """'Dec 29, 2025' — the ride's local date, for sync log lines."""
    if not unix:
        return "(no date)"
    return datetime.fromtimestamp(unix + (offset_s or 0), timezone.utc).strftime("%b %-d, %Y")


def _activity_day(con, act_id: int) -> str:
    row = con.execute("SELECT COALESCE(creation_time_override_s, creation_time_s), "
                      "seconds_from_gmt_at_sync FROM activities WHERE id=?", (act_id,)).fetchone()
    return ride_day(row[0], row[1]) if row else "(no date)"


def _points_from_json(track_points: list) -> list:
    """RWGPS JSON track points → the raw-point dicts compute_import() takes.
    Used only when the FIT download is unavailable."""
    pts = []
    for tp in track_points or []:
        if tp.get("x") is None or tp.get("y") is None:
            continue
        pts.append({
            "lat": float(tp["y"]), "lon": float(tp["x"]),
            "alt_m": float(tp.get("e") or 0.0), "ts": tp.get("t"),
            "hr": tp.get("h"), "cad": tp.get("c"), "pwr": tp.get("p"),
            "temp_c": tp.get("T"),
            "fit_dist_m": tp.get("d"),
            "fit_speed_mps": (tp["s"] / 3.6) if tp.get("s") is not None else None,
        })
    return pts


def _summary_overrides(trip: dict, st: dict) -> dict:
    """Prefer RWGPS's own summary numbers (what its site shows) over ones
    recomputed from the points, where RWGPS has them."""
    def has(k): return trip.get(k) is not None
    out = dict(st)
    if has("distance"):       out["dist_mi"]       = trip["distance"] * M_TO_MI
    if has("duration"):       out["elapsed_s"]     = int(trip["duration"])
    if has("moving_time"):    out["moving_s"]      = int(trip["moving_time"])
    if has("elevation_gain"): out["climb_ft"]      = trip["elevation_gain"] * M_TO_FT
    if has("elevation_loss"): out["descent_ft"]    = trip["elevation_loss"] * M_TO_FT
    if has("avg_hr"):         out["avg_hr"]        = trip["avg_hr"]
    if has("max_hr"):         out["max_hr"]        = trip["max_hr"]
    if has("avg_cad"):        out["avg_cad"]       = trip["avg_cad"]
    if has("avg_watts"):      out["avg_power"]     = trip["avg_watts"]
    if has("max_watts"):      out["max_power"]     = trip["max_watts"]
    if has("max_speed"):      out["max_speed_mph"] = trip["max_speed"] * KMH_TO_MPH
    if out.get("moving_s"):
        out["avg_speed_mph"] = out["dist_mi"] / (out["moving_s"] / 3600)
    return out


def _attributes_json(trip: dict, name: str, activity_type: str, st: dict) -> str:
    from app.routers.fitgpx import _build_attrs_json
    flat = json.loads(_build_attrs_json(
        name, activity_type, st["elapsed_s"], st["moving_s"], st["dist_mi"],
        st["climb_ft"], st["descent_ft"], st["avg_hr"], st["max_hr"], st["avg_cad"],
        st["avg_speed_mph"], st["max_speed_mph"], st["avg_power"], st["max_power"],
        trip.get("calories"),
    ))
    gear = trip.get("gear") or {}
    gear_name = " ".join(x for x in (gear.get("make"), gear.get("model")) if x) \
                or gear.get("description")
    place = ", ".join(x for x in (trip.get("locality"), trip.get("administrative_area")) if x)
    for key, val in (("notes", (trip.get("description") or "").strip()),
                     ("equipment", gear_name),
                     ("computer", trip.get("device")),
                     ("location", place)):
        if val:
            flat += [key, val]
    return json.dumps(flat)


async def import_photos(client: httpx.AsyncClient, token: str, user_id: int,
                        activity_id: int, photos: list, db_path: str) -> int:
    """Copy a trip's photos into the activity's uploaded media. Skips photos
    already imported. Returns how many were added."""
    from app.routers.photos import _ensure_user_media_table, _user_uploads_dir
    if not photos:
        return 0
    _ensure_user_media_table()
    con = sqlite3.connect(db_path, timeout=30)
    try:
        have = {r[0] for r in con.execute(
            "SELECT rwgps_photo_id FROM user_media WHERE activity_id=? AND rwgps_photo_id IS NOT NULL",
            (activity_id,))}
        added = 0
        for ph in photos:
            pid, url = ph.get("id"), ph.get("url")
            if not pid or not url or pid in have:
                continue
            resp = await _get(client, url, token)
            if resp.status_code != 200 or not resp.content:
                continue
            filename = f"rwgps_{pid}.jpg"
            (_user_uploads_dir(activity_id) / filename).write_bytes(resp.content)
            con.execute(
                "INSERT INTO user_media (user_id, activity_id, filename, original_name, caption, rwgps_photo_id) "
                "VALUES (?,?,?,?,?,?)",
                (user_id, activity_id, filename, filename, ph.get("caption") or None, pid))
            con.commit()
            added += 1
            await asyncio.sleep(REQUEST_DELAY_S)
        return added
    finally:
        con.close()


async def import_trip(client: httpx.AsyncClient, db, token: str, user_id: int,
                      trip_id: int) -> tuple:
    """Bring one RWGPS trip into Ascent. Returns (outcome, activity_id, message)
    where outcome is imported | linked | updated | skipped."""
    from app.routers.fitgpx import (_insert_activity, compute_import,
                                    parse_fit_bytes)
    con = sqlite3.connect(db.path, timeout=30)
    try:
        blocked = False
        try:
            blocked = bool(con.execute(
                "SELECT 1 FROM rwgps_deleted_trips WHERE user_id=? AND rwgps_trip_id=?",
                (user_id, trip_id)).fetchone())
        except sqlite3.OperationalError:
            pass  # table not created until the first delete
        existing = con.execute(
            "SELECT id, name, local_name, strava_activity_id FROM activities "
            "WHERE user_id=? AND rwgps_trip_id=?",
            (user_id, trip_id)).fetchone()
    finally:
        con.close()

    resp = await _get(client, f"{RWGPS_API}/trips/{trip_id}.json", token)
    if resp.status_code != 200:
        return "skipped", None, f"Trip {trip_id}: Ride with GPS returned {resp.status_code}"
    trip = resp.json().get("trip") or {}
    name = trip.get("name") or "Ride with GPS activity"
    start_unix, tz_offset = _start_and_offset(trip.get("departed_at"))
    day = ride_day(start_unix, tz_offset)
    if blocked:
        return "skipped", None, f"{day} · {name}: deleted in Ascent — skipped"

    if existing:
        # Already here. Follow a rename on RWGPS only for an activity that is
        # on RWGPS alone: one also on Strava keeps Strava's name (that is where
        # rides get named; RWGPS often has only the device's "Morning Ride").
        # A rename made in Ascent always wins.
        act_id, cur_name, local_name, strava_id = existing
        if strava_id or local_name or (cur_name or "") == name:
            return "skipped", act_id, f"{day} · {cur_name or name}: already in Ascent"
        from app.strava_importer import patch_attributes_name
        con = sqlite3.connect(db.path, timeout=30)
        try:
            attrs = con.execute("SELECT attributes_json FROM activities WHERE id=?",
                                (act_id,)).fetchone()[0]
            con.execute("UPDATE activities SET name=?, attributes_json=? WHERE id=?",
                        (name, patch_attributes_name(attrs, name), act_id))
            con.commit()
        finally:
            con.close()
        return "updated", act_id, f"{day} · {name}: renamed from {cur_name!r}"

    dist_mi = (trip.get("distance") or 0) * M_TO_MI

    if start_unix is not None:
        con = sqlite3.connect(db.path, timeout=30)
        try:
            link_id = find_link_candidate(con, user_id, start_unix, dist_mi, "rwgps_trip_id")
            if link_id:
                con.execute("UPDATE activities SET rwgps_trip_id=? WHERE id=?", (trip_id, link_id))
                con.commit()
                link_name = con.execute("SELECT name FROM activities WHERE id=?",
                                        (link_id,)).fetchone()[0] or name
        finally:
            con.close()
        if link_id:
            n = await import_photos(client, token, user_id, link_id, trip.get("photos"), db.path)
            extra = f", {n} photo{'s' if n != 1 else ''} added" if n else ""
            return "linked", link_id, f"{day} · {link_name}: linked to the activity already in Ascent{extra}"

    # New to Ascent: the original FIT file, else the JSON track points.
    fit_name = fit_type = None
    raw_pts  = []
    await asyncio.sleep(REQUEST_DELAY_S)
    fit = await _get(client, f"{RWGPS_API}/trips/{trip_id}.fit", token)
    if fit.status_code == 200 and fit.content:
        try:
            fit_name, fit_type, fit_start, raw_pts = parse_fit_bytes(fit.content, None)
            start_unix = start_unix or fit_start
        except (ValueError, ImportError):
            raw_pts = []
    if not raw_pts:
        raw_pts = _points_from_json(trip.get("track_points"))
    if not raw_pts:
        return "skipped", None, f"{day} · {name}: no GPS data — skipped"
    if start_unix is None:
        start_unix = raw_pts[0].get("ts") or 0

    st = _summary_overrides(trip, compute_import(start_unix, raw_pts, use_fit_fields=True))
    activity_type = ACTIVITY_TYPES.get(trip.get("activity_type") or "") or fit_type or "Ride"
    extra_cols = {
        "source":                   "rwgps",
        "rwgps_trip_id":            trip_id,
        "time_zone":                trip.get("time_zone"),
        "seconds_from_gmt_at_sync": tz_offset,
        "attributes_json":          _attributes_json(trip, name, activity_type, st),
    }
    if all(trip.get(k) is not None for k in ("sw_lat", "sw_lng", "ne_lat", "ne_lng")):
        extra_cols.update(map_min_lat=trip["sw_lat"], map_max_lat=trip["ne_lat"],
                          map_min_lon=trip["sw_lng"], map_max_lon=trip["ne_lng"])
    act_id = _insert_activity(
        db, user_id, name, activity_type, start_unix, st["dist_mi"],
        st["elapsed_s"], st["moving_s"], st["climb_ft"], st["descent_ft"],
        st["avg_hr"], st["max_hr"], st["avg_cad"],
        st["avg_speed_mph"], st["max_speed_mph"],
        st["avg_power"], st["max_power"], trip.get("calories"),
        st["start_lat"], st["start_lon"], st["points_rows"],
        extra_cols=extra_cols,
    )
    n = await import_photos(client, token, user_id, act_id, trip.get("photos"), db.path)
    extra = f", {n} photo{'s' if n != 1 else ''}" if n else ""
    return "imported", act_id, f"{day} · {name} ({st['dist_mi']:.1f} mi{extra})"


async def trip_exists(client: httpx.AsyncClient, token: Optional[str], trip_id) -> Optional[bool]:
    """True/False when RWGPS answers clearly, None when it cannot be told."""
    if not token or not trip_id:
        return None
    try:
        resp = await _get(client, f"{RWGPS_API}/trips/{trip_id}.json", token)
    except (RwgpsAuthError, httpx.HTTPError):
        return None
    if resp.status_code == 200:
        return True
    if resp.status_code in (403, 404):
        return False
    return None


async def delete_trip(db, user_id: int, trip_id: int) -> tuple:
    """Apply a trip deleted on RWGPS. Returns (outcome, message), outcome is
    deleted | unlinked | skipped."""
    from app.routers.strava import get_fresh_token
    from app.strava_importer import strava_activity_exists
    con = sqlite3.connect(db.path, timeout=30)
    try:
        row = con.execute(
            "SELECT id, name, strava_activity_id FROM activities WHERE user_id=? AND rwgps_trip_id=?",
            (user_id, trip_id)).fetchone()
        day = _activity_day(con, row[0]) if row else ""
    finally:
        con.close()
    if not row:
        return "skipped", f"Trip {trip_id}: deleted on Ride with GPS, not in Ascent"
    act_id, name, strava_id = row
    if strava_id:
        try:
            token = await get_fresh_token(user_id=user_id)
        except Exception:
            token = None
        if await strava_activity_exists(token, strava_id) is not False:
            # Still on Strava (or Strava could not be asked): keep the activity.
            con = sqlite3.connect(db.path, timeout=30)
            try:
                con.execute("UPDATE activities SET rwgps_trip_id=NULL WHERE id=?", (act_id,))
                con.commit()
            finally:
                con.close()
            return "unlinked", f"{day} · {name}: deleted on Ride with GPS, kept (still on Strava)"
    db.delete_activities([act_id], user_id=user_id)
    return "deleted", f"{day} · {name}: deleted (removed from Ride with GPS)"


def _latest_actions(items: list, rwgps_user_id) -> dict:
    """Collapse sync items to the last created/updated/deleted action per trip
    of the user's own. Pins (added/removed) are not imports."""
    out = {}
    for it in sorted(items, key=lambda i: i.get("datetime") or ""):
        if it.get("item_type") != "trip" or it.get("action") not in ("created", "updated", "deleted"):
            continue
        if rwgps_user_id and it.get("item_user_id") and str(it["item_user_id"]) != str(rwgps_user_id):
            continue
        out[it["item_id"]] = it["action"]
    return out


_sync_locks: dict = {}


async def sync(db, user_id: int, full: bool = False):
    """Async generator of progress events (same shape as the Strava sync):
    start / progress / imported / error / done.

    One sync per user at a time: a webhook arriving while the user runs a sync
    waits for it rather than importing the same trips alongside it."""
    lock = _sync_locks.setdefault(user_id, asyncio.Lock())
    async with lock:
        async for ev in _sync(db, user_id, full):
            yield ev


async def _sync(db, user_id: int, full: bool):
    tokens = db.get_user_rwgps_tokens(user_id)
    token  = tokens.get("access_token")
    if not token:
        yield {"type": "error", "msg": "Not connected — connect Ride with GPS first"}
        return
    user   = db.get_user(user_id) or {}
    cursor = None if full else user.get("rwgps_sync_cursor")
    since  = cursor or "1970-01-01"

    counts = {"imported": 0, "linked": 0, "updated": 0, "deleted": 0, "skipped": 0}
    failures = 0

    saved_cursor = None   # sent with "done" so the page can update its "Changes since" label

    def done_event():
        parts = [f"{v} {k}" for k, v in counts.items() if v and k != "skipped"]
        msg = "Done — " + (", ".join(parts) if parts else "nothing new")
        if counts["skipped"]:
            msg += f" ({counts['skipped']} unchanged or skipped)"
        return {"type": "done", "msg": msg, "imported": counts["imported"],
                "linked": counts["linked"], "skipped": counts["skipped"],
                **({"last_sync": saved_cursor} if saved_cursor else {})}

    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        try:
            resp = await _get(client, f"{RWGPS_API}/sync.json", token,
                              params={"since": since, "assets": "trips"})
        except RwgpsAuthError as e:
            yield {"type": "error", "msg": str(e)}
            return
        except httpx.HTTPError as e:
            yield {"type": "error", "msg": f"Ride with GPS unreachable: {e}"}
            return
        if resp.status_code != 200:
            yield {"type": "error", "msg": f"Ride with GPS sync failed ({resp.status_code})"}
            return
        data    = resp.json()
        actions = _latest_actions(data.get("items") or [], user.get("rwgps_user_id"))
        new_cursor = (data.get("meta") or {}).get("rwgps_datetime")

        what = "your whole Ride with GPS library" if not cursor else "changes since your last sync"
        yield {"type": "start", "msg": f"Checking {what}: {len(actions)} activities to process…"}

        for trip_id, action in actions.items():
            try:
                if action == "deleted":
                    outcome, msg = await delete_trip(db, user_id, trip_id)
                else:
                    outcome, _, msg = await import_trip(client, db, token, user_id, trip_id)
            except RwgpsAuthError as e:
                yield {"type": "error", "msg": str(e)}
                return
            except Exception as e:
                failures += 1
                yield {"type": "error", "msg": f"Trip {trip_id}: {e}"}
                continue
            counts[outcome] = counts.get(outcome, 0) + 1
            ev_type = "imported" if outcome in ("imported", "linked", "updated", "deleted", "unlinked") \
                      else "progress"
            yield {"type": ev_type, "msg": ("✓ " if ev_type == "imported" else "") + msg,
                   "imported": counts["imported"], "linked": counts["linked"],
                   "skipped": counts["skipped"]}

    # Advance the cursor only when every item went through, so a failed one is
    # retried next time (re-processing is harmless: imports are idempotent).
    if new_cursor and not failures:
        db.set_rwgps_sync_cursor(user_id, new_cursor)
        saved_cursor = new_cursor
    yield done_event()


async def sync_quietly(db, user_id: int) -> None:
    """Run a sync to completion without a listener (webhook / scheduled sync)."""
    async for _ in sync(db, user_id):
        pass
