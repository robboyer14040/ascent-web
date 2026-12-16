"""Admin reconcile view: diff a year of Strava against what Ascent holds.

The point of the page is to name WHY an activity is missing, so these pin each
cause the diff can report — especially 'orphaned', the user_id=NULL rows that
are invisible to every per-user total and therefore silently shrink the year.
"""

import datetime as dt
import json
import sqlite3

import pytest

PDT = dt.timezone(dt.timedelta(hours=-8))


def _epoch(y, mo, d, h=10, mi=0, tz=PDT):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp())


def _strava_act(sid, name, when, miles, sport="Ride"):
    return {
        "id": sid, "name": name, "sport_type": sport,
        "start_date_local": when, "distance": miles * 1609.344, "moving_time": 3600,
    }


@pytest.fixture
def strava_year(monkeypatch):
    """Stub the Strava activity feed. Mutate `feed` to shape each test."""
    feed = []

    class _Resp:
        status_code = 200
        def __init__(self, p): self._p = p
        def json(self): return self._p
        def raise_for_status(self): return None

    class _Client:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def get(self, url, **kw):
            if kw.get("params", {}).get("page", 1) > 1:
                return _Resp([])
            return _Resp(feed)

    import httpx
    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    return feed


@pytest.fixture
def admin_client(client, test_db, make_user):
    from app.auth import create_session_token, SESSION_COOKIE
    uid = make_user(username="Boss", is_admin=True)
    test_db._con.execute(
        "UPDATE users SET strava_tokens_json=? WHERE id=?",
        ('{"access_token":"tok","refresh_token":"ref","expires_at":4000000000}', uid))
    test_db._con.commit()
    client.cookies.set(SESSION_COOKIE, create_session_token(uid))
    client.user_id = uid
    return client


def _link(test_db, activity_id, strava_id, user_id="keep"):
    sets, params = ["strava_activity_id = ?"], [strava_id]
    if user_id != "keep":
        sets.append("user_id = ?"); params.append(user_id)
    params.append(activity_id)
    test_db._con.execute(f"UPDATE activities SET {', '.join(sets)} WHERE id = ?", params)
    test_db._con.commit()


# ── access control ───────────────────────────────────────────────────────────

def test_page_and_data_require_admin(authed_client):
    """A signed-in non-admin gets no page and no data."""
    page = authed_client.get("/strava/reconcile")
    assert "Admin access required" in page.text

    r = authed_client.get("/strava/reconcile/data?year=2026")
    assert r.status_code == 403


def test_page_and_data_require_a_session(client):
    page = client.get("/strava/reconcile", follow_redirects=False)
    assert page.status_code == 303 and "/login" in page.headers["location"]

    r = client.get("/strava/reconcile/data?year=2026")
    assert r.status_code == 401


def test_admin_gets_the_page(admin_client):
    r = admin_client.get("/strava/reconcile")
    assert r.status_code == 200
    assert "Reconcile with Strava" in r.text


# ── the diff ─────────────────────────────────────────────────────────────────

def test_matching_year_reports_no_difference(admin_client, test_db, add_activity, strava_year):
    uid = admin_client.user_id
    aid = add_activity(user_id=uid, name="Ride", distance_mi=10.0,
                       creation_time_s=_epoch(2026, 5, 2))
    _link(test_db, aid, 77)
    strava_year.append(_strava_act(77, "Ride", "2026-05-02T10:00:00Z", 10.0))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert d["strava"]["count"] == 1 and d["ascent"]["count"] == 1
    assert d["missing"] == [] and d["extra"] == []


def test_orphaned_row_is_named_as_the_cause(admin_client, test_db, add_activity, strava_year):
    """The real-world case: user_id=NULL, so the ride vanishes from every total."""
    uid = admin_client.user_id
    aid = add_activity(user_id=uid, name="Drone Testing", distance_mi=36.5,
                       creation_time_s=_epoch(2026, 8, 21))
    _link(test_db, aid, 19842348374, user_id=None)
    strava_year.append(_strava_act(19842348374, "Drone Testing", "2026-08-21T09:00:00Z", 36.5))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert d["ascent"]["count"] == 0, "an orphaned row must not count toward the year"
    assert d["strava"]["count"] == 1
    assert len(d["missing"]) == 1
    m = d["missing"][0]
    assert m["cause"] == "orphaned"
    assert m["name"] == "Drone Testing"
    assert "no user" in m["detail"]


def test_never_imported_is_distinguished_from_orphaned(admin_client, strava_year):
    strava_year.append(_strava_act(555, "Lost Ride", "2026-03-04T08:00:00Z", 42.0))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert [m["cause"] for m in d["missing"]] == ["never-imported"]
    assert d["missing"][0]["distance_mi"] == 42.0


def test_blocklisted_activity_is_named(admin_client, test_db, strava_year):
    uid = admin_client.user_id
    test_db.block_strava_activities(uid, [888])
    strava_year.append(_strava_act(888, "Deleted Ride", "2026-06-06T08:00:00Z", 5.0))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert [m["cause"] for m in d["missing"]] == ["blocklisted"]


def test_activity_under_another_user_is_named(admin_client, test_db, add_activity,
                                              make_user, strava_year):
    other = make_user(username="Someone")
    aid = add_activity(user_id=other, name="Theirs", distance_mi=12.0,
                       creation_time_s=_epoch(2026, 7, 7))
    _link(test_db, aid, 4242)
    strava_year.append(_strava_act(4242, "Theirs", "2026-07-07T08:00:00Z", 12.0))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert [m["cause"] for m in d["missing"]] == ["other-user"]
    assert str(other) in d["missing"][0]["detail"]


def test_ascent_only_activity_is_listed_as_extra(admin_client, add_activity, strava_year):
    """A GPX import has no Strava id — it inflates Ascent's total, not Strava's."""
    add_activity(user_id=admin_client.user_id, name="Manual GPX", distance_mi=8.0,
                 creation_time_s=_epoch(2026, 2, 2))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert d["ascent"]["count"] == 1 and d["strava"]["count"] == 0
    assert [e["name"] for e in d["extra"]] == ["Manual GPX"]


def test_other_years_are_not_compared(admin_client, test_db, add_activity, strava_year):
    """Strava's feed is filtered on start_date_local, the same year Ascent buckets by."""
    uid = admin_client.user_id
    aid = add_activity(user_id=uid, name="Last year", distance_mi=9.0,
                       creation_time_s=_epoch(2025, 5, 5))
    _link(test_db, aid, 31)
    strava_year.append(_strava_act(31, "Last year", "2025-05-05T08:00:00Z", 9.0))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert d["strava"]["count"] == 0 and d["ascent"]["count"] == 0
    assert d["missing"] == [] and d["extra"] == []


def test_missing_distance_is_summed_into_the_gap(admin_client, test_db, add_activity, strava_year):
    """The headline number: Strava total minus Ascent total equals what's missing."""
    uid = admin_client.user_id
    kept = add_activity(user_id=uid, name="Counted", distance_mi=20.0,
                        creation_time_s=_epoch(2026, 4, 1))
    _link(test_db, kept, 1)
    lost = add_activity(user_id=uid, name="Orphan", distance_mi=53.7,
                        creation_time_s=_epoch(2026, 8, 22))
    _link(test_db, lost, 2, user_id=None)
    strava_year.append(_strava_act(1, "Counted", "2026-04-01T08:00:00Z", 20.0))
    strava_year.append(_strava_act(2, "Orphan", "2026-08-22T08:00:00Z", 53.7))

    d = admin_client.get("/strava/reconcile/data?year=2026").json()
    gap = round(d["strava"]["distance_mi"] - d["ascent"]["distance_mi"], 1)
    assert gap == 53.7
    assert round(sum(m["distance_mi"] for m in d["missing"]), 1) == 53.7


def test_no_strava_connection_reports_cleanly(client, test_db, make_user):
    from app.auth import create_session_token, SESSION_COOKIE
    uid = make_user(username="Boss2", is_admin=True)
    client.cookies.set(SESSION_COOKIE, create_session_token(uid))
    d = client.get("/strava/reconcile/data?year=2026").json()
    assert "not connected" in d["error"].lower()


# ── the one write this page makes ────────────────────────────────────────────

def test_adopt_requires_admin(authed_client):
    assert authed_client.post("/strava/reconcile/adopt?year=2026").status_code == 403


def test_adopt_requires_a_session(client):
    assert client.post("/strava/reconcile/adopt?year=2026").status_code == 401


def test_adopt_claims_the_orphan_and_the_year_total_recovers(admin_client, test_db,
                                                             add_activity, strava_year):
    uid = admin_client.user_id
    aid = add_activity(user_id=uid, name="SC4 LSD Ride", distance_mi=53.66,
                       creation_time_s=_epoch(2026, 8, 22))
    _link(test_db, aid, 19857816810, user_id=None)
    strava_year.append(_strava_act(19857816810, "SC4 LSD Ride", "2026-08-22T09:00:00Z", 53.66))

    before = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert before["ascent"]["count"] == 0
    assert [m["cause"] for m in before["missing"]] == ["orphaned"]

    r = admin_client.post("/strava/reconcile/adopt?year=2026")
    assert r.status_code == 200 and r.json()["adopted"] == 1

    after = admin_client.get("/strava/reconcile/data?year=2026").json()
    assert after["ascent"]["count"] == 1
    assert after["missing"] == [], "the row counts now, so nothing is missing"
    assert after["ascent"]["distance_mi"] == 53.7   # the true sum, rounded once


def test_adopt_never_takes_another_users_activity(admin_client, test_db, add_activity,
                                                  make_user, strava_year):
    other = make_user(username="NotMe")
    aid = add_activity(user_id=other, name="Theirs", distance_mi=12.0,
                       creation_time_s=_epoch(2026, 7, 7))
    _link(test_db, aid, 4242)
    strava_year.append(_strava_act(4242, "Theirs", "2026-07-07T08:00:00Z", 12.0))

    assert admin_client.post("/strava/reconcile/adopt?year=2026").json()["adopted"] == 0
    owner = test_db._con.execute(
        "SELECT user_id FROM activities WHERE id=?", (aid,)).fetchone()[0]
    assert owner == other


def test_adopt_ignores_orphans_outside_the_year(admin_client, test_db, add_activity,
                                                strava_year):
    """Only ids Strava lists for the chosen year are claimed."""
    uid = admin_client.user_id
    aid = add_activity(user_id=uid, name="Old orphan", distance_mi=30.0,
                       creation_time_s=_epoch(2025, 3, 3))
    _link(test_db, aid, 777, user_id=None)
    strava_year.append(_strava_act(777, "Old orphan", "2025-03-03T08:00:00Z", 30.0))

    assert admin_client.post("/strava/reconcile/adopt?year=2026").json()["adopted"] == 0
    owner = test_db._con.execute(
        "SELECT user_id FROM activities WHERE id=?", (aid,)).fetchone()[0]
    assert owner is None
