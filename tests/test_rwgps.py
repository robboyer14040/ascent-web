"""Ride with GPS sync: import, cross-source linking with Strava, the delete
rule (an activity is deleted only when gone from both services), the webhook,
and the Sync / Settings pages.

RWGPS and Strava are stubbed at the httpx.AsyncClient layer; `routes` maps a
URL fragment to the response each test wants.
"""

import asyncio
import hashlib
import hmac
import json
import sqlite3

import pytest

from app import rwgps_importer

import datetime as _dt

DEPARTED = "2025-04-05T10:05:43-07:00"
START = int(_dt.datetime.fromisoformat(DEPARTED).timestamp())


def _trip(tid=501, name="Coast loop", miles=20.0, **kw):
    t = {
        "id": tid, "name": name, "description": "Windy", "departed_at": DEPARTED,
        "time_zone": "America/Los_Angeles", "activity_type": "cycling:gravel",
        "distance": miles * 1609.344, "duration": 4000, "moving_time": 3600,
        "elevation_gain": 300, "elevation_loss": 290, "avg_hr": 140, "max_hr": 170,
        "avg_watts": 180, "max_watts": 500, "max_speed": 50.0, "calories": 900,
        "device": "Garmin Edge 840", "locality": "Santa Cruz", "administrative_area": "CA",
        "gear": {"make": "Specialized", "model": "Diverge"},
        "sw_lat": 36.9, "sw_lng": -122.1, "ne_lat": 37.0, "ne_lng": -122.0,
        "track_points": [
            {"x": -122.05 + i * 0.001, "y": 36.95, "e": 10 + i, "t": START + i * 10,
             "d": i * 90.0, "s": 32.4, "h": 140, "c": 85, "p": 180, "T": 15}
            for i in range(20)
        ],
        "photos": [],
    }
    t.update(kw)
    return t


class _Resp:
    def __init__(self, status=200, payload=None, content=b""):
        self.status_code = status
        self._payload = payload
        self.content = content if payload is None else json.dumps(payload).encode()
        self.headers = {}
        self.text = self.content.decode(errors="replace")

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


@pytest.fixture
def routes(monkeypatch):
    """URL fragment → _Resp. Unmatched GETs are 404. Records every URL hit."""
    table = {}
    table["_hits"] = []

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        async def get(self, url, **kw):
            table["_hits"].append(url)
            for frag, resp in table.items():
                if not frag.startswith("_") and frag in url:
                    return resp
            return _Resp(404, {"errors": ["not found"]})

        async def post(self, url, **kw):
            table["_hits"].append(url)
            return table.get("_post", _Resp(200, {}))

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(rwgps_importer, "REQUEST_DELAY_S", 0)
    return table


@pytest.fixture
def rw_user(test_db, make_user, monkeypatch):
    import app.routers.strava as strava_mod
    monkeypatch.setenv("ASCENT_DB_PATH", test_db.path)   # photos live beside the DB
    monkeypatch.setattr(strava_mod, "db_getter", lambda: test_db)   # Strava token lookup
    uid = make_user()
    test_db.set_user_rwgps(uid, {"access_token": "rw-tok", "user_id": 77})
    return uid


def _run(gen):
    async def _collect():
        return [ev async for ev in gen]
    return asyncio.run(_collect())


def _sync_feed(routes, items, cursor="2025-04-06T00:00:00Z"):
    routes["/api/v1/sync.json"] = _Resp(200, {"items": items,
                                              "meta": {"rwgps_datetime": cursor}})


def _item(tid, action="created", when="2025-04-05T18:00:00Z", owner=77):
    return {"item_type": "trip", "item_id": tid, "item_user_id": owner,
            "action": action, "datetime": when}


def _row(test_db, sql, args=()):
    con = sqlite3.connect(test_db.path)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _set_strava(test_db, aid, sid, uid):
    con = sqlite3.connect(test_db.path)
    con.execute("UPDATE activities SET strava_activity_id=?, source='strava' WHERE id=?", (sid, aid))
    con.execute("UPDATE users SET strava_tokens_json=? WHERE id=?",
                ('{"access_token":"st","refresh_token":"r","expires_at":4000000000}', uid))
    con.commit()
    con.close()


# ── import ────────────────────────────────────────────────────────────────────

def test_full_sync_imports_new_trip_complete(test_db, rw_user, routes):
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip()})
    # No FIT download available → falls back to the JSON track points.
    events = _run(rwgps_importer.sync(test_db, rw_user, full=True))

    assert events[-1]["type"] == "done" and events[-1]["imported"] == 1
    rows = _row(test_db, "SELECT id, name, source, rwgps_trip_id, points_count, distance_mi, "
                         "time_zone, seconds_from_gmt_at_sync, creation_time_s, attributes_json "
                         "FROM activities WHERE user_id=?", (rw_user,))
    assert len(rows) == 1
    aid, name, source, tid, npts, dist, tz, off, start, attrs = rows[0]
    assert (name, source, tid, npts) == ("Coast loop", "rwgps", 501, 20)
    assert dist == pytest.approx(20.0, abs=0.01)          # RWGPS's own summary distance
    assert (tz, off, start) == ("America/Los_Angeles", -7 * 3600, START)
    flat = json.loads(attrs)
    a = dict(zip(flat[::2], flat[1::2]))
    assert a["activity"] == "GravelRide"
    assert a["notes"] == "Windy" and a["equipment"] == "Specialized Diverge"
    assert a["computer"] == "Garmin Edge 840" and a["location"] == "Santa Cruz, CA"
    # The cursor advanced, so the next sync asks only for changes.
    assert test_db.get_user(rw_user)["rwgps_sync_cursor"] == "2025-04-06T00:00:00Z"


def test_trip_matching_a_strava_activity_is_linked_not_duplicated(
        test_db, rw_user, routes, add_activity):
    aid = add_activity(user_id=rw_user, name="Strava copy", distance_mi=20.05,
                       creation_time_s=START + 20)
    _set_strava(test_db, aid, 9001, rw_user)
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip(
        photos=[{"id": 31, "url": "https://ridewithgps.com/api/v1/photos/31/abc.jpg",
                 "caption": "Summit"}])})
    routes["/photos/31/"] = _Resp(200, content=b"\xff\xd8jpeg")

    events = _run(rwgps_importer.sync(test_db, rw_user, full=True))

    assert any("linked" in e.get("msg", "") for e in events)
    assert (events[-1]["imported"], events[-1]["linked"]) == (0, 1)
    rows = _row(test_db, "SELECT id, strava_activity_id, rwgps_trip_id, source FROM activities "
                         "WHERE user_id=?", (rw_user,))
    assert rows == [(aid, 9001, 501, "strava")]          # one activity, both ids
    media = _row(test_db, "SELECT filename, caption, rwgps_photo_id FROM user_media "
                          "WHERE activity_id=?", (aid,))
    assert media == [("rwgps_31.jpg", "Summit", 31)]
    assert not any(".fit" in u for u in routes["_hits"])  # linked: no FIT download

    # A second sync does not fetch the same photo again.
    routes["_hits"].clear()
    _run(rwgps_importer.sync(test_db, rw_user, full=True))
    assert not any("/photos/31/" in u for u in routes["_hits"])


def test_trip_deleted_in_ascent_is_not_reimported(test_db, rw_user, routes):
    test_db.block_rwgps_trips(rw_user, [501])
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip()})
    _run(rwgps_importer.sync(test_db, rw_user, full=True))
    assert _row(test_db, "SELECT COUNT(*) FROM activities") == [(0,)]


def test_deleting_in_ascent_blocklists_the_rwgps_trip(authed_client, test_db, add_activity):
    aid = add_activity(user_id=authed_client.user_id)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501 WHERE id=?", (aid,))
    test_db._con.commit()
    assert authed_client.delete(f"/activities/{aid}").status_code == 200
    assert _row(test_db, "SELECT rwgps_trip_id FROM rwgps_deleted_trips") == [(501,)]


def test_failed_item_keeps_the_cursor_for_a_retry(test_db, rw_user, routes, monkeypatch):
    test_db.set_rwgps_sync_cursor(rw_user, "2025-01-01T00:00:00Z")
    _sync_feed(routes, [_item(501)])

    async def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(rwgps_importer, "import_trip", boom)
    events = _run(rwgps_importer.sync(test_db, rw_user))
    assert any(e["type"] == "error" for e in events)
    assert test_db.get_user(rw_user)["rwgps_sync_cursor"] == "2025-01-01T00:00:00Z"
    assert "last_sync" not in events[-1]


def test_done_event_carries_the_new_cursor(test_db, rw_user, routes):
    _sync_feed(routes, [])
    events = _run(rwgps_importer.sync(test_db, rw_user))
    cursor = test_db.get_user(rw_user)["rwgps_sync_cursor"]
    assert cursor and events[-1]["last_sync"] == cursor


def test_latest_action_wins_and_other_users_pins_are_ignored():
    items = [_item(1, "created", "2025-01-01"), _item(1, "deleted", "2025-01-02"),
             _item(2, "updated", "2025-01-01"),
             {**_item(3, "added"), "item_user_id": 999},      # someone else's pinned trip
             _item(4, "created", owner=999)]
    assert rwgps_importer._latest_actions(items, 77) == {1: "deleted", 2: "updated"}


# ── delete rule ───────────────────────────────────────────────────────────────

def _linked(test_db, add_activity, uid, strava=True):
    aid = add_activity(user_id=uid, distance_mi=20.0, creation_time_s=START)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501, source='rwgps' WHERE id=?", (aid,))
    test_db._con.commit()
    if strava:
        _set_strava(test_db, aid, 9001, uid)
    return aid


def test_rwgps_delete_of_rwgps_only_activity_deletes_it(test_db, rw_user, routes, add_activity):
    _linked(test_db, add_activity, rw_user, strava=False)
    _sync_feed(routes, [_item(501, "deleted")])
    _run(rwgps_importer.sync(test_db, rw_user))
    assert _row(test_db, "SELECT COUNT(*) FROM activities") == [(0,)]


def test_rwgps_delete_keeps_activity_still_on_strava(test_db, rw_user, routes, add_activity):
    aid = _linked(test_db, add_activity, rw_user)
    _sync_feed(routes, [_item(501, "deleted")])
    routes["strava.com/api/v3/activities/9001"] = _Resp(200, {"id": 9001})
    _run(rwgps_importer.sync(test_db, rw_user))
    assert _row(test_db, "SELECT id, strava_activity_id, rwgps_trip_id FROM activities") == \
        [(aid, 9001, None)]


def test_rwgps_delete_removes_activity_gone_from_strava_too(test_db, rw_user, routes, add_activity):
    _linked(test_db, add_activity, rw_user)
    _sync_feed(routes, [_item(501, "deleted")])
    # Strava stub: unmatched → 404, i.e. deleted there as well.
    _run(rwgps_importer.sync(test_db, rw_user))
    assert _row(test_db, "SELECT COUNT(*) FROM activities") == [(0,)]


def test_strava_delete_keeps_activity_still_on_rwgps(test_db, rw_user, routes, add_activity):
    from app.routers.strava import _apply_strava_activity_delete
    aid = _linked(test_db, add_activity, rw_user)
    test_db._con.execute("UPDATE activities SET local_media_items_json='[\"a.jpg\"]' WHERE id=?", (aid,))
    test_db._con.commit()
    routes["/api/v1/trips/501.json"] = _Resp(200, {"trip": _trip()})
    asyncio.run(_apply_strava_activity_delete(rw_user, 9001))
    assert _row(test_db, "SELECT id, strava_activity_id, rwgps_trip_id, local_media_items_json "
                         "FROM activities") == [(aid, None, 501, None)]


def test_strava_delete_of_strava_only_activity_deletes_it(test_db, rw_user, routes, add_activity):
    from app.routers.strava import _apply_strava_activity_delete
    aid = add_activity(user_id=rw_user)
    _set_strava(test_db, aid, 9001, rw_user)
    asyncio.run(_apply_strava_activity_delete(rw_user, 9001))
    assert _row(test_db, "SELECT COUNT(*) FROM activities") == [(0,)]


def test_unconfirmed_strava_delete_is_ignored(test_db, rw_user, routes, add_activity):
    """Webhook events are unsigned: only Strava's own 404 makes a delete real."""
    from app.routers.strava import _apply_strava_activity_delete
    aid = add_activity(user_id=rw_user)
    _set_strava(test_db, aid, 9001, rw_user)
    routes["strava.com/api/v3/activities/9001"] = _Resp(200, {"id": 9001})
    asyncio.run(_apply_strava_activity_delete(rw_user, 9001))
    assert _row(test_db, "SELECT id FROM activities") == [(aid,)]


# ── Strava side ───────────────────────────────────────────────────────────────

def test_strava_import_links_to_existing_rwgps_activity(test_db, make_user, add_activity):
    from app.strava_importer import StravaImporter
    uid = make_user()
    aid = add_activity(user_id=uid, distance_mi=20.0, creation_time_s=START)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501, source='rwgps' WHERE id=?", (aid,))
    test_db._con.commit()
    act = {"id": 9001, "name": "Strava name", "start_date": "2025-04-05T17:06:10Z",
           "distance": 20.04 * 1609.344, "visibility": "everyone"}
    assert StravaImporter(test_db.path).insert_activity_summary(act, user_id=uid) == aid
    assert _row(test_db, "SELECT id, strava_activity_id, rwgps_trip_id, source, strava_visibility "
                         "FROM activities") == [(aid, 9001, 501, "rwgps", "everyone")]


def test_new_strava_import_is_labelled_strava(test_db, make_user):
    from app.strava_importer import StravaImporter
    uid = make_user()
    act = {"id": 42, "name": "R", "start_date": "2025-04-05T17:06:10Z", "distance": 1000}
    aid = StravaImporter(test_db.path).insert_activity_summary(act, user_id=uid)
    assert _row(test_db, "SELECT source FROM activities WHERE id=?", (aid,)) == [("strava",)]


def test_strava_recent_mode_ignores_newer_rwgps_rides(test_db, make_user, add_activity):
    uid = make_user()
    old = add_activity(user_id=uid, creation_time_s=1000)
    _set_strava(test_db, old, 1, uid)
    add_activity(user_id=uid, creation_time_s=5000)   # RWGPS-only, newer
    assert test_db.get_last_sync_time(user_id=uid) == 5000
    assert test_db.get_last_sync_time(user_id=uid, strava_only=True) == 1000


def test_existing_rows_get_a_source(test_db, add_activity, make_user):
    from app.db import AscentDB
    uid = make_user()
    a1, a2 = add_activity(user_id=uid), add_activity(user_id=uid)
    test_db._con.execute("UPDATE activities SET strava_activity_id=5, source=NULL WHERE id=?", (a1,))
    test_db._con.execute("UPDATE activities SET source=NULL WHERE id=?", (a2,))
    test_db._con.commit()
    AscentDB(test_db.path).close()                   # migration runs on open
    assert _row(test_db, "SELECT id, source FROM activities ORDER BY id") == \
        [(a1, "strava"), (a2, "file")]


# ── webhook ───────────────────────────────────────────────────────────────────

def _signed(body: dict, secret="shh"):
    raw = json.dumps(body).encode()
    return raw, hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def test_webhook_rejects_bad_signature(client, monkeypatch):
    monkeypatch.setenv("RWGPS_API_SECRET", "shh")
    raw, _ = _signed({"notifications": []})
    r = client.post("/rwgps/webhook", content=raw, headers={"x-rwgps-signature": "00"})
    assert r.status_code == 401


def test_webhook_syncs_each_user_once_and_handles_disconnect(client, test_db, make_user, monkeypatch):
    monkeypatch.setenv("RWGPS_API_SECRET", "shh")
    a, b = make_user(), make_user()
    test_db.set_user_rwgps(a, {"access_token": "t1", "user_id": 77})
    test_db.set_user_rwgps(b, {"access_token": "t2", "user_id": 88})
    synced = []

    async def fake_sync(db, uid):
        synced.append(uid)
    monkeypatch.setattr(rwgps_importer, "sync_quietly", fake_sync)

    raw, sig = _signed({"notifications": [
        {"user_id": 77, "item_type": "trip", "item_id": 1, "action": "created"},
        {"user_id": 77, "item_type": "trip", "item_id": 2, "action": "updated"},
        {"user_id": 88, "item_type": "authorization", "action": "deleted"},
    ]})
    r = client.post("/rwgps/webhook", content=raw, headers={"x-rwgps-signature": sig})
    assert r.status_code == 200
    assert synced == [a]
    assert test_db.get_user_rwgps_tokens(b) == {}


# ── pages ─────────────────────────────────────────────────────────────────────

def test_sync_page_has_separate_sections(authed_client, monkeypatch):
    monkeypatch.setenv("RWGPS_CLIENT_ID", "id")
    monkeypatch.setenv("RWGPS_CLIENT_SECRET", "sec")
    html = authed_client.get("/strava/sync").text
    import re
    titles = [re.sub(r"<[^>]+>|\s+", " ", t).strip()
              for t in re.findall(r'<h1 class="src-title">(.*?)</h1>', html, re.S)]
    assert titles == ["Strava", "Ride with GPS"]
    assert 'href="/rwgps/connect"' in html


def test_settings_offers_rwgps_connect_and_disconnect(authed_client, test_db, monkeypatch):
    monkeypatch.setenv("RWGPS_CLIENT_ID", "id")
    monkeypatch.setenv("RWGPS_CLIENT_SECRET", "sec")
    assert 'href="/rwgps/connect"' in authed_client.get("/settings").text
    test_db.set_user_rwgps(authed_client.user_id, {"access_token": "t", "user_id": 5, "name": "Pat"})
    html = authed_client.get("/settings").text
    assert "Connected as Pat" in html and "/rwgps/disconnect" in html


def test_disconnect_keeps_activities(authed_client, test_db, add_activity, routes):
    uid = authed_client.user_id
    test_db.set_user_rwgps(uid, {"access_token": "t", "user_id": 5})
    aid = add_activity(user_id=uid)
    r = authed_client.get("/rwgps/disconnect", follow_redirects=False)
    assert r.status_code == 303
    assert test_db.get_user_rwgps_tokens(uid) == {}
    assert _row(test_db, "SELECT id FROM activities") == [(aid,)]


def test_original_fit_file_is_preferred_over_json_points(test_db, rw_user, routes, monkeypatch):
    import app.routers.fitgpx as fitgpx
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip()})
    routes["/trips/501.fit"] = _Resp(200, content=b"FIT-BYTES")
    seen = {}

    def fake_parse(data, filename):
        seen["data"] = data
        pts = [{"lat": 36.9, "lon": -122.0 + i * 1e-3, "alt_m": 5.0, "ts": START + i,
                "hr": 120, "cad": None, "pwr": None, "temp_c": None,
                "fit_dist_m": i * 90.0, "fit_speed_mps": 9.0} for i in range(7)]
        return "file name", "Ride", START, pts
    monkeypatch.setattr(fitgpx, "parse_fit_bytes", fake_parse)

    _run(rwgps_importer.sync(test_db, rw_user, full=True))
    assert seen["data"] == b"FIT-BYTES"
    assert _row(test_db, "SELECT name, points_count FROM activities") == [("Coast loop", 7)]


def test_resync_keeps_the_strava_name_of_a_linked_activity(test_db, rw_user, routes, add_activity):
    """RWGPS often has only the device's 'Morning Ride'; the Strava title wins."""
    aid = add_activity(user_id=rw_user, name="SC4A -> Alba", distance_mi=20.0, creation_time_s=START)
    _set_strava(test_db, aid, 9001, rw_user)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501 WHERE id=?", (aid,))
    test_db._con.commit()
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip(name="Morning Ride")})
    events = _run(rwgps_importer.sync(test_db, rw_user, full=True))
    assert _row(test_db, "SELECT name FROM activities WHERE id=?", (aid,)) == [("SC4A -> Alba",)]
    assert events[-1]["msg"] == "Done — nothing new (1 unchanged or skipped)"


def test_rwgps_rename_applies_to_rwgps_only_activity(test_db, rw_user, routes, add_activity):
    aid = add_activity(user_id=rw_user, name="Morning Ride", distance_mi=20.0, creation_time_s=START)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501, source='rwgps' WHERE id=?", (aid,))
    test_db._con.commit()
    _sync_feed(routes, [_item(501, "updated")])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip(name="Coast loop")})
    _run(rwgps_importer.sync(test_db, rw_user))
    assert _row(test_db, "SELECT name FROM activities WHERE id=?", (aid,)) == [("Coast loop",)]


def test_strava_link_takes_the_strava_name(test_db, make_user, add_activity):
    from app.strava_importer import StravaImporter
    uid = make_user()
    aid = add_activity(user_id=uid, name="Morning Ride", distance_mi=20.0, creation_time_s=START,
                       attrs=["name", "Morning Ride"])
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501, source='rwgps' WHERE id=?", (aid,))
    test_db._con.commit()
    act = {"id": 9001, "name": "Swanton Bonny Doon", "start_date": "2025-04-05T17:06:10Z",
           "distance": 20.0 * 1609.344}
    StravaImporter(test_db.path).insert_activity_summary(act, user_id=uid)
    name, attrs = _row(test_db, "SELECT name, attributes_json FROM activities WHERE id=?", (aid,))[0]
    assert name == "Swanton Bonny Doon"
    assert json.loads(attrs)[1] == "Swanton Bonny Doon"


def test_log_lines_show_date_and_the_ascent_name(test_db, rw_user, routes, add_activity):
    aid = add_activity(user_id=rw_user, name="Swanton Bonny Doon", distance_mi=20.0,
                       creation_time_s=START + 10)
    _set_strava(test_db, aid, 9001, rw_user)
    _sync_feed(routes, [_item(501)])
    routes["/trips/501.json"] = _Resp(200, {"trip": _trip(name="Morning Ride")})
    msgs = [e["msg"] for e in _run(rwgps_importer.sync(test_db, rw_user, full=True))]
    assert "✓ Apr 5, 2025 · Swanton Bonny Doon: linked to the activity already in Ascent" in msgs
    msgs = [e["msg"] for e in _run(rwgps_importer.sync(test_db, rw_user, full=True))]
    assert "Apr 5, 2025 · Swanton Bonny Doon: already in Ascent" in msgs


def test_strava_sync_reports_links_separately(test_db, make_user, add_activity, monkeypatch):
    from app.strava_importer import StravaImporter
    uid = make_user()
    aid = add_activity(user_id=uid, name="Morning Ride", distance_mi=20.0, creation_time_s=START)
    test_db._con.execute("UPDATE activities SET rwgps_trip_id=501, source='rwgps' WHERE id=?", (aid,))
    test_db._con.commit()
    feed = [{"id": 9001, "name": "Swanton Bonny Doon", "start_date": "2025-04-05T17:06:10Z",
             "start_date_local": "2025-04-05T10:06:10Z", "distance": 20.0 * 1609.344}]

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **kw):
            page = (kw.get("params") or {}).get("page", 1)
            return _Resp(200, feed if page == 1 else [])
    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _Client)

    events = _run(StravaImporter(test_db.path).sync("tok", user_id=uid))
    done = events[-1]
    assert (done["imported"], done["linked"]) == (0, 1)
    assert "✓ Apr 5, 2025 · Swanton Bonny Doon: linked to the Ride with GPS activity already in Ascent" \
        in [e["msg"] for e in events]
