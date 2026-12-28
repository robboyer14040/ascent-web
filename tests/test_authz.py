"""Authorization regression tests for the endpoints that were missing an auth check.

Each test pins one rule:
  - anonymous callers are refused (401/403), never served;
  - a logged-in peer cannot reach another user's private data or mutate their rows;
  - the opt-in sharing model (`share_activities` / `share_segments`) still works,
    so closing the holes must not break cross-user compare or the share pages.
"""

import sqlite3

import pytest


def _client_for(uid):
    """A fresh TestClient carrying `uid`'s session cookie — a distinct browser."""
    from starlette.testclient import TestClient
    from app.auth import create_session_token, SESSION_COOKIE
    import app.main as main_mod
    c = TestClient(main_mod.app)
    c.cookies.set(SESSION_COOKIE, create_session_token(uid))
    return c


def _set_sharing(test_db, uid, *, activities=0, segments=0):
    test_db._con.execute(
        "UPDATE users SET share_activities=?, share_segments=? WHERE id=?",
        (activities, segments, uid))
    test_db._con.commit()


TRACK = [(40.0, -105.0, 1600.0), (40.001, -105.001, 1610.0), (40.002, -105.002, 1620.0)]


# ── DELETE /api/activities ────────────────────────────────────────────────────

def test_anon_cannot_delete_activities(client, make_user, add_activity, test_db):
    victim = make_user()
    aid = add_activity(user_id=victim, name="Victim's ride")

    r = client.request("DELETE", "/api/activities", json={"ids": [aid]})
    assert r.status_code == 401, r.text
    assert test_db.get_activity(aid) is not None


def test_peer_cannot_delete_another_users_activities(authed_client, make_user,
                                                     add_activity, test_db):
    victim = make_user()
    aid = add_activity(user_id=victim, name="Victim's ride")

    r = authed_client.request("DELETE", "/api/activities", json={"ids": [aid]})
    assert r.json()["deleted"] == 0
    assert test_db.get_activity(aid) is not None


def test_owner_can_still_delete_own_activities(authed_client, add_activity, test_db):
    aid = add_activity(user_id=authed_client.user_id, name="Mine")

    r = authed_client.request("DELETE", "/api/activities", json={"ids": [aid]})
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] == 1
    assert test_db.get_activity(aid) is None


def test_mixed_delete_removes_only_own_activities(authed_client, make_user,
                                                  add_activity, test_db):
    """A batch naming someone else's id deletes only the caller's own rows."""
    mine = add_activity(user_id=authed_client.user_id, name="Mine")
    theirs = add_activity(user_id=make_user(), name="Theirs")

    r = authed_client.request("DELETE", "/api/activities",
                              json={"ids": [mine, theirs]})
    assert r.json()["deleted"] == 1
    assert test_db.get_activity(mine) is None
    assert test_db.get_activity(theirs) is not None


# ── activity read endpoints (charts / geojson / laps) ─────────────────────────

READ_PATHS = ("charts", "geojson", "laps")


@pytest.mark.parametrize("leaf", READ_PATHS)
def test_anon_cannot_read_activity_data(client, make_user, add_activity, leaf):
    aid = add_activity(user_id=make_user(), name="Private", points=TRACK)
    r = client.get(f"/api/activities/{aid}/{leaf}")
    assert r.status_code == 401, f"{leaf}: {r.status_code}"


@pytest.mark.parametrize("leaf", READ_PATHS)
def test_peer_cannot_read_unshared_activity(authed_client, make_user,
                                            add_activity, test_db, leaf):
    owner = make_user()
    _set_sharing(test_db, owner, activities=0)
    aid = add_activity(user_id=owner, name="Private", points=TRACK)

    r = authed_client.get(f"/api/activities/{aid}/{leaf}")
    assert r.status_code == 403, f"{leaf}: {r.status_code}"


@pytest.mark.parametrize("leaf", READ_PATHS)
def test_owner_can_read_own_activity(authed_client, add_activity, leaf):
    aid = add_activity(user_id=authed_client.user_id, name="Mine", points=TRACK)
    assert authed_client.get(f"/api/activities/{aid}/{leaf}").status_code == 200


@pytest.mark.parametrize("leaf", READ_PATHS)
def test_peer_can_read_shared_activity(authed_client, make_user, add_activity,
                                       test_db, leaf):
    """share_activities=1 is an opt-in to cross-user reads — compare.js relies on it."""
    owner = make_user()
    _set_sharing(test_db, owner, activities=1)
    aid = add_activity(user_id=owner, name="Shared", points=TRACK)

    r = authed_client.get(f"/api/activities/{aid}/{leaf}")
    assert r.status_code == 200, f"{leaf}: {r.text}"


def test_unowned_activity_stays_readable(authed_client, add_activity):
    """Legacy rows with user_id NULL remain visible to any logged-in user."""
    aid = add_activity(user_id=None, name="Legacy", points=TRACK)
    assert authed_client.get(f"/api/activities/{aid}/geojson").status_code == 200


def test_missing_activity_is_404_for_logged_in_user(authed_client):
    assert authed_client.get("/api/activities/999999/geojson").status_code == 404


# ── /api/schema ───────────────────────────────────────────────────────────────

def test_anon_cannot_read_schema(client):
    assert client.get("/api/schema").status_code == 401


def test_logged_in_user_can_read_schema(authed_client):
    assert authed_client.get("/api/schema").status_code == 200


# ── weather-location IDOR ─────────────────────────────────────────────────────

def test_anon_cannot_read_weather_location(client, make_user, add_activity):
    aid = add_activity(user_id=make_user(), name="Private", points=TRACK)
    assert client.get(f"/api/activities/{aid}/weather-location").status_code == 401


def test_peer_cannot_read_unshared_weather_location(authed_client, make_user,
                                                    add_activity, test_db):
    owner = make_user()
    _set_sharing(test_db, owner, activities=0)
    aid = add_activity(user_id=owner, name="Private", points=TRACK)
    r = authed_client.get(f"/api/activities/{aid}/weather-location")
    assert r.status_code == 403


# ── admin-only database endpoints ─────────────────────────────────────────────

def test_anon_cannot_create_database(client, tmp_path):
    target = tmp_path / "evil.ascentdb"
    r = client.post("/api/db/create", json={"path": str(target)})
    assert r.status_code == 401, r.text
    assert not target.exists(), "anon created a DB and repointed the app at it"


def test_anon_cannot_switch_database(client, db_path):
    r = client.post("/api/db/switch", json={"path": db_path})
    assert r.status_code == 401, r.text


def test_non_admin_cannot_create_database(authed_client, tmp_path):
    target = tmp_path / "evil.ascentdb"
    r = authed_client.post("/api/db/create", json={"path": str(target)})
    assert r.status_code == 403, r.text
    assert not target.exists()


def test_non_admin_cannot_switch_database(authed_client, db_path):
    r = authed_client.post("/api/db/switch", json={"path": db_path})
    assert r.status_code == 403, r.text


def test_admin_passes_the_db_switch_gate(client, make_user, db_path, monkeypatch):
    """The admin page's own call path must keep working.

    The switch itself is stubbed: performing it would repoint the process-wide
    DB and rewrite ASCENT_DB_PATH in the real .env. We assert the authorization
    decision, which is what this change is about.
    """
    from app.routers import settings as settings_mod
    calls = []
    monkeypatch.setattr(settings_mod, "_switch_to", lambda path: calls.append(path))

    from app.auth import create_session_token, SESSION_COOKIE
    client.cookies.set(SESSION_COOKIE,
                       create_session_token(make_user(is_admin=True)))
    r = client.post("/api/db/switch", json={"path": db_path})

    assert r.status_code == 200, r.text
    assert calls == [db_path], "admin was gated out of its own endpoint"


# ── segments: write + read ────────────────────────────────────────────────────

def _make_segment(test_db, activity_id, name="Seg"):
    import json
    test_db._ensure_segments_table()
    cur = test_db._con.execute(
        "INSERT INTO segments (name, activity_id, start_idx, end_idx, length_km, "
        "min_lat, max_lat, min_lon, max_lon, points_json, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,strftime('%s','now'))",
        (name, activity_id, 0, 2, 0.3, 40.0, 40.002, -105.002, -105.0,
         json.dumps([[p[0], p[1]] for p in TRACK])),
    )
    test_db._con.commit()
    return cur.lastrowid


def test_anon_cannot_create_segment(client, make_user, add_activity):
    aid = add_activity(user_id=make_user(), points=TRACK)
    r = client.post("/api/segments", json={
        "name": "Hack", "activity_id": aid, "start_idx": 0, "end_idx": 2})
    assert r.status_code == 401, r.text


def test_anon_cannot_delete_segment(client, make_user, add_activity, test_db):
    aid = add_activity(user_id=make_user(), points=TRACK)
    sid = _make_segment(test_db, aid)

    assert client.delete(f"/api/segments/{sid}").status_code == 401
    assert test_db.get_segment(sid) is not None


def test_peer_cannot_delete_another_users_segment(authed_client, make_user,
                                                  add_activity, test_db):
    aid = add_activity(user_id=make_user(), points=TRACK)
    sid = _make_segment(test_db, aid)

    assert authed_client.delete(f"/api/segments/{sid}").status_code == 403
    assert test_db.get_segment(sid) is not None


def test_peer_cannot_rename_another_users_segment(authed_client, make_user,
                                                  add_activity, test_db):
    aid = add_activity(user_id=make_user(), points=TRACK)
    sid = _make_segment(test_db, aid, name="Original")

    r = authed_client.patch(f"/api/segments/{sid}", json={"name": "Renamed"})
    assert r.status_code == 403, r.text
    assert test_db.get_segment(sid)["name"] == "Original"


def test_peer_cannot_rename_shared_segment(authed_client, make_user,
                                           add_activity, test_db):
    """share_segments grants READ, not write."""
    owner = make_user()
    _set_sharing(test_db, owner, segments=1)
    aid = add_activity(user_id=owner, points=TRACK)
    sid = _make_segment(test_db, aid, name="Original")

    r = authed_client.patch(f"/api/segments/{sid}", json={"name": "Renamed"})
    assert r.status_code == 403, r.text
    assert test_db.get_segment(sid)["name"] == "Original"


def test_owner_can_delete_own_segment(authed_client, add_activity, test_db):
    aid = add_activity(user_id=authed_client.user_id, points=TRACK)
    sid = _make_segment(test_db, aid)

    assert authed_client.delete(f"/api/segments/{sid}").status_code == 200
    assert test_db.get_segment(sid) is None


def test_anon_cannot_run_saved_segment_compare(client, make_user,
                                               add_activity, test_db):
    aid = add_activity(user_id=make_user(), points=TRACK)
    sid = _make_segment(test_db, aid)
    r = client.post("/api/segment/compare-saved",
                    json={"segment_id": sid, "activity_id": aid})
    assert r.status_code == 401, r.text


def test_anon_cannot_run_manual_segment_compare(client, make_user,
                                                add_activity, test_db):
    aid = add_activity(user_id=make_user(), points=TRACK)
    sid = _make_segment(test_db, aid)
    r = client.post("/api/segment/compare-manual",
                    json={"activity_ids": [aid], "segment_id": sid})
    assert r.status_code == 401, r.text


def test_peer_cannot_manual_compare_unshared_activity(authed_client, make_user,
                                                      add_activity, test_db):
    """compare-manual returns the named activities' tracks — each must be visible."""
    owner = make_user()
    _set_sharing(test_db, owner, activities=0, segments=1)
    aid = add_activity(user_id=owner, points=TRACK)
    sid = _make_segment(test_db, aid)
    r = authed_client.post("/api/segment/compare-manual",
                           json={"activity_ids": [aid], "segment_id": sid})
    assert r.status_code == 403, r.text


# ── Strava webhook: forged deauthorization ────────────────────────────────────

def _strava_user_with_ride(test_db, make_user, add_activity):
    uid = make_user()
    test_db._con.execute(
        "UPDATE users SET strava_athlete_id=?, strava_tokens_json=? WHERE id=?",
        ("12345", '{"access_token":"tok","refresh_token":"ref",'
                  '"expires_at":4000000000}', uid))
    test_db._con.commit()
    aid = add_activity(user_id=uid, name="Strava ride")
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=? WHERE id=?", (999, aid))
    test_db._con.commit()
    return uid, aid


def _stub_refresh(monkeypatch, *, revoked: bool):
    """Stand in for the Strava token refresh the webhook uses as proof."""
    import httpx
    from app.routers import strava as strava_mod

    async def _fake(tokens, user_id=None):
        if revoked:
            raise httpx.HTTPStatusError(
                "invalid_grant",
                request=httpx.Request("POST", strava_mod.STRAVA_TOKEN_URL),
                response=httpx.Response(400))
        return dict(tokens)

    monkeypatch.setattr(strava_mod, "refresh_tokens", _fake)


def test_forged_deauth_webhook_does_not_delete_activities(client, make_user,
                                                          add_activity, test_db,
                                                          monkeypatch):
    """An unauthenticated POST claiming an athlete deauthorized must not wipe
    their data while that athlete's stored Strava token is still valid."""
    uid, aid = _strava_user_with_ride(test_db, make_user, add_activity)
    _stub_refresh(monkeypatch, revoked=False)   # grant still alive → forged

    r = client.post("/strava/webhook", json={
        "object_type": "athlete", "aspect_type": "delete", "owner_id": 12345})

    assert r.status_code == 200, "Strava requires a 200 regardless"
    assert test_db.get_activity(aid) is not None, "forged webhook wiped data"
    row = test_db._con.execute(
        "SELECT strava_athlete_id FROM users WHERE id=?", (uid,)).fetchone()
    assert row[0] == "12345", "forged webhook cleared Strava credentials"


# ── Strava activity proxy ─────────────────────────────────────────────────────

def test_anon_cannot_proxy_strava_activities(client):
    """This endpoint spends the server's Strava quota — it must require a session."""
    assert client.get("/strava/api/activities").status_code == 401


def test_genuine_deauth_webhook_still_deletes_activities(client, make_user,
                                                         add_activity, test_db,
                                                         monkeypatch):
    """Strava's deauthorization contract must keep working: once the grant is
    really revoked, the athlete's imported data and credentials are removed."""
    uid, aid = _strava_user_with_ride(test_db, make_user, add_activity)
    _stub_refresh(monkeypatch, revoked=True)

    r = client.post("/strava/webhook", json={
        "object_type": "athlete", "aspect_type": "delete", "owner_id": 12345})

    assert r.status_code == 200
    assert test_db.get_activity(aid) is None, "genuine deauth did not delete"
    row = test_db._con.execute(
        "SELECT strava_athlete_id, strava_tokens_json FROM users WHERE id=?",
        (uid,)).fetchone()
    assert row[0] is None and row[1] is None, "credentials not cleared"


def test_deauth_webhook_fails_closed_on_network_error(client, make_user,
                                                      add_activity, test_db,
                                                      monkeypatch):
    """If we cannot reach Strava to confirm, keep the data."""
    import httpx
    from app.routers import strava as strava_mod
    uid, aid = _strava_user_with_ride(test_db, make_user, add_activity)

    async def _boom(tokens, user_id=None):
        raise httpx.ConnectError("no network")
    monkeypatch.setattr(strava_mod, "refresh_tokens", _boom)

    r = client.post("/strava/webhook", json={
        "object_type": "athlete", "aspect_type": "delete", "owner_id": 12345})

    assert r.status_code == 200
    assert test_db.get_activity(aid) is not None, "deleted data on an unconfirmed deauth"


def test_deauth_webhook_without_stored_tokens_does_not_delete(client, make_user,
                                                              add_activity, test_db):
    """No stored grant means nothing can prove the claim, so nothing is deleted.

    Guards the gap where a forged event could wipe any athlete whose tokens had
    already been cleared — the absence of a token is not evidence of revocation.
    """
    uid = make_user()
    test_db._con.execute(
        "UPDATE users SET strava_athlete_id=?, strava_tokens_json=NULL WHERE id=?",
        ("12345", uid))
    test_db._con.commit()
    aid = add_activity(user_id=uid, name="Strava ride")
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=? WHERE id=?", (999, aid))
    test_db._con.commit()

    r = client.post("/strava/webhook", json={
        "object_type": "athlete", "aspect_type": "delete", "owner_id": 12345})

    assert r.status_code == 200
    assert test_db.get_activity(aid) is not None, "forged webhook wiped data"


# ── secrets hygiene ───────────────────────────────────────────────────────────

def test_secret_key_refused_on_a_deployed_server(monkeypatch):
    """Signing sessions with the repo's published dev key must never happen on
    a server — the cookie would be forgeable by anyone who has read the source."""
    from app import auth as auth_mod
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv("FLY_APP_NAME", "ascent-web")

    with pytest.raises(RuntimeError, match="SECRET_KEY is not set"):
        auth_mod._secret_key()


def test_secret_key_falls_back_only_on_a_dev_machine(monkeypatch):
    from app import auth as auth_mod
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("ASCENT_HTTPS", raising=False)

    assert auth_mod._secret_key() == auth_mod._DEV_SECRET_KEY


def test_configured_secret_key_is_used_everywhere(monkeypatch):
    from app import auth as auth_mod
    monkeypatch.setenv("SECRET_KEY", "a-real-key")
    monkeypatch.setenv("FLY_APP_NAME", "ascent-web")

    assert auth_mod._secret_key() == "a-real-key"


@pytest.mark.parametrize("env,value", [("FLY_APP_NAME", "ascent-web"),
                                       ("ASCENT_HTTPS", "true")])
def test_reset_link_is_not_logged_on_a_deployed_server(client, make_user, test_db,
                                                       monkeypatch, caplog, env, value):
    """The reset token is a credential; request logs are retained and readable."""
    import logging
    monkeypatch.setenv(env, value)
    monkeypatch.setenv("SECRET_KEY", "a-real-key")
    test_db._con.execute("UPDATE users SET email=? WHERE id=?",
                         ("reset@example.com", make_user()))
    test_db._con.commit()

    with caplog.at_level(logging.DEBUG):
        r = client.post("/forgot-password", data={"email": "reset@example.com"},
                        follow_redirects=False)

    assert r.status_code == 303
    assert "reset-password?token=" not in caplog.text, "reset token leaked to logs"


def test_reset_link_is_logged_on_a_dev_machine_without_smtp(client, make_user,
                                                            test_db, monkeypatch,
                                                            caplog):
    """Locally with no SMTP the console is the only delivery channel — keep it."""
    import logging
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("ASCENT_HTTPS", raising=False)
    monkeypatch.setattr("app.mailer.smtp_configured", lambda: False)
    test_db._con.execute("UPDATE users SET email=? WHERE id=?",
                         ("reset2@example.com", make_user()))
    test_db._con.commit()

    with caplog.at_level(logging.DEBUG):
        client.post("/forgot-password", data={"email": "reset2@example.com"},
                    follow_redirects=False)

    assert "reset-password?token=" in caplog.text


@pytest.mark.parametrize("env,value", [("FLY_APP_NAME", "ascent-web"),
                                       ("ASCENT_HTTPS", "true")])
def test_deployed_server_refuses_to_start_without_secret_key(monkeypatch, env, value):
    """A bad deploy must fail its health check, not boot and serve broken auth."""
    from starlette.testclient import TestClient
    import app.main as main_mod
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.setenv(env, value)

    with pytest.raises(RuntimeError, match="refusing to start"):
        with TestClient(main_mod.app):
            pass


def test_dev_server_starts_without_secret_key(monkeypatch, test_db):
    from starlette.testclient import TestClient
    import app.main as main_mod
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("ASCENT_HTTPS", raising=False)
    main_mod.set_db(test_db)

    with TestClient(main_mod.app) as c:
        assert c.get("/favicon.ico").status_code == 204


def test_deployed_server_starts_with_secret_key(monkeypatch, test_db):
    from starlette.testclient import TestClient
    import app.main as main_mod
    monkeypatch.setenv("SECRET_KEY", "a-real-key")
    monkeypatch.setenv("FLY_APP_NAME", "ascent-web")
    main_mod.set_db(test_db)

    with TestClient(main_mod.app) as c:
        assert c.get("/favicon.ico").status_code == 204


# ── post-login redirect must stay on this site ────────────────────────────────

def _user_with_password(test_db, make_user, password="correct-horse"):
    from app.auth import hash_password
    uid = make_user(password_hash=hash_password(password))
    email = test_db.get_user(uid)["email"]
    return email, password


OFFSITE_NEXTS = [
    "https://evil.example.com/phish",
    "http://evil.example.com",
    "//evil.example.com",            # protocol-relative — browsers go off-site
    "/\\evil.example.com",           # backslash variant of the same trick
    "javascript:alert(1)",
    "data:text/html,<script>1</script>",
    "/next\r\nSet-Cookie: a=b",      # header injection attempt
]


@pytest.mark.parametrize("bad", OFFSITE_NEXTS)
def test_login_refuses_offsite_redirect(client, make_user, test_db, bad):
    """A successful login must never hand the browser to another origin."""
    email, password = _user_with_password(test_db, make_user)

    r = client.post("/login", data={"email": email, "password": password,
                                    "next": bad}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/", f"open redirect via {bad!r}"


@pytest.mark.parametrize("good", ["/", "/activities", "/tours?year=2026",
                                  "/activities#anchor"])
def test_login_preserves_same_site_redirect(client, make_user, test_db, good):
    """Legitimate deep links still work — that's what `next` is for."""
    email, password = _user_with_password(test_db, make_user)

    r = client.post("/login", data={"email": email, "password": password,
                                    "next": good}, follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == good


@pytest.mark.parametrize("bad", OFFSITE_NEXTS)
def test_login_page_does_not_echo_offsite_next(client, bad):
    """The hidden field feeds the POST, so it must be sanitised on the way in."""
    r = client.get("/login", params={"next": bad})
    assert r.status_code == 200
    assert "evil.example.com" not in r.text
    assert "javascript:" not in r.text


def test_failed_login_keeps_next_but_cannot_inject_params(client, make_user, test_db):
    """The retry URL is built from `next`; it must not smuggle extra params."""
    email, _ = _user_with_password(test_db, make_user)

    r = client.post("/login", data={"email": email, "password": "wrong",
                                    "next": "/activities&error=Totally+fine"},
                    follow_redirects=False)

    assert r.status_code == 303
    loc = r.headers["location"]
    assert "Totally+fine" not in loc, f"attacker controlled the error text: {loc}"


def test_failed_login_round_trips_a_legitimate_next(client, make_user, test_db):
    email, _ = _user_with_password(test_db, make_user)

    r = client.post("/login", data={"email": email, "password": "wrong",
                                    "next": "/activities"},
                    follow_redirects=False)

    assert r.status_code == 303
    assert "next=%2Factivities" in r.headers["location"] or \
           "next=/activities" in r.headers["location"]


# ── second wave: routes that read the session but never gated on it ───────────
# These called get_session_user_id() and then passed the result straight into a
# user-scoped query. With no session uid was None, which several DB helpers
# treat as "no filter" rather than "no access".

ANON_JSON_GETS = [
    "/api/stats/recent",
    "/api/stats/monthly",
    "/api/stats/weekly",
    "/api/stats/yearly",
    "/api/coach/state",
    "/api/coach/messages",
    "/api/coach/goals/archived",
    "/api/coach/usage",
    "/api/settings/keys",
    "/strava/status",
    "/strava/reconcile/data",
]


@pytest.mark.parametrize("path", ANON_JSON_GETS)
def test_anon_is_refused_on_session_scoped_reads(client, path):
    assert client.get(path).status_code == 401, path


def test_anon_cannot_read_another_users_activities_via_stats(client, make_user,
                                                             add_activity):
    """The sharpest case: an unscoped get_activities() returned every user's rows."""
    add_activity(user_id=make_user(), name="VICTIM-PRIVATE-RIDE")

    r = client.get("/api/stats/recent")

    assert r.status_code == 401
    assert "VICTIM-PRIVATE-RIDE" not in r.text


def test_anon_cannot_read_another_users_coach_goal(client, make_user, test_db):
    """_active_goal(user_id=None) matched the first goal row of any user."""
    victim = test_db.get_user(make_user())["id"]
    con = test_db._con
    con.execute("""CREATE TABLE IF NOT EXISTS coach_goals (
        id INTEGER PRIMARY KEY, user_id INTEGER, goal_text TEXT,
        created_at INTEGER, archived_at INTEGER)""")
    con.execute("INSERT INTO coach_goals (user_id, goal_text, created_at) "
                "VALUES (?, 'VICTIM-SECRET-GOAL', 1)", (victim,))
    con.commit()

    for path in ("/api/coach/state", "/api/coach/messages"):
        r = client.get(path)
        assert r.status_code == 401, path
        assert "VICTIM-SECRET-GOAL" not in r.text, path


def test_anon_cannot_overwrite_the_server_anthropic_key(client, monkeypatch, tmp_path):
    """The no-session branch wrote the key into the server's .env and environ."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-original")

    r = client.post("/api/settings/anthropic-key", json={"key": "sk-ant-attacker"})

    assert r.status_code == 401, r.text
    import os
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-original"


def test_anon_cannot_spend_the_anthropic_key_via_chat(client):
    r = client.post("/api/coach/chat", json={"message": "hello"})
    assert r.status_code == 401, r.text


def test_anon_cannot_set_a_coach_goal(client):
    r = client.post("/api/coach/goal", json={"goal_text": "Win the Tour"})
    assert r.status_code == 401, r.text


def test_anon_cannot_delete_the_strava_token_file(client, tmp_path, monkeypatch):
    """GET /strava/disconnect unlinked the legacy token file with no session."""
    from app.routers import strava as strava_mod
    token_file = tmp_path / "strava_tokens.json"
    token_file.write_text('{"refresh_token":"keep-me"}')
    monkeypatch.setattr(strava_mod, "_tokens_path", lambda: token_file)

    r = client.get("/strava/disconnect", follow_redirects=False)

    assert r.status_code == 401, r.text
    assert token_file.exists(), "anon deleted the server's Strava token file"


def test_anon_strava_connect_goes_to_login(client):
    """Page routes bounce to login rather than 401."""
    r = client.get("/strava/connect", follow_redirects=False)
    assert r.status_code == 303
    assert "/login" in r.headers["location"]


def test_anon_cannot_run_segment_compare(client, make_user, add_activity):
    """Without a session the candidate search covered every user's activities."""
    aid = add_activity(user_id=make_user(), points=TRACK)
    r = client.post("/api/segment/compare",
                    json={"activity_id": aid, "start_idx": 0, "end_idx": 2})
    assert r.status_code == 401, r.text


def test_anon_cannot_list_segments_for_an_activity(client, make_user, add_activity):
    aid = add_activity(user_id=make_user(), points=TRACK)
    assert client.get(f"/api/segments/for-activity/{aid}").status_code == 401


def test_owner_still_reads_their_own_stats_and_coach_state(authed_client, add_activity):
    """The gating must not break the signed-in dashboard."""
    add_activity(user_id=authed_client.user_id, name="Mine")
    for path in ("/api/stats/recent", "/api/stats/monthly", "/api/stats/yearly",
                 "/api/coach/state", "/api/settings/keys"):
        assert authed_client.get(path).status_code == 200, path


# ── Strava-backed activity routes, the token file, and photos ─────────────────
# The owner's share_activities setting is what lets other users view an activity
# on the Activities page, so every rule is pinned both ways.

@pytest.fixture
def strava_stub(monkeypatch, test_db, db_path):
    """Stub Strava. Records whose token was asked for and any edit pushed."""
    import httpx
    import app.routers.api as api_mod
    import app.routers.photos as photos_mod
    import app.routers.strava as strava_mod
    monkeypatch.setenv("ASCENT_DB_PATH", db_path)
    photos_mod._ensure_video_column()      # lazily added; resync writes to it
    calls = {"token_for": [], "pushed": []}

    async def fake_token(user_id=None):
        calls["token_for"].append(user_id)
        return f"token-{user_id}"

    async def fake_push(**kw):
        calls["pushed"].append(kw["name"])

    async def fake_photos(activity_id, force=False):
        return {"filenames": [], "video_map": {}}

    async def fake_get(self, url, **kw):
        body = ({"latlng": {"data": [[40.0, -105.0], [40.1, -105.1]]},
                 "time": {"data": [0, 10]}} if url.endswith("/streams")
                else {"id": 99, "name": "From Strava"})
        return httpx.Response(200, json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(strava_mod, "get_fresh_token", fake_token)
    monkeypatch.setattr(api_mod, "_push_activity_to_strava", fake_push)
    monkeypatch.setattr(photos_mod, "resolve_photos", fake_photos)
    monkeypatch.setattr(httpx.AsyncClient, "get", fake_get)
    return calls


def _strava_activity(test_db, add_activity, owner, **kw):
    aid = add_activity(user_id=owner, name="Ride", **kw)
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=99 WHERE id=?", (aid,))
    test_db._con.commit()
    return aid


@pytest.mark.parametrize("leaf", ("fetch-points", "resync"))
def test_strava_routes_refuse_anon_and_unshared_peer(client, make_user, add_activity,
                                                     test_db, strava_stub, leaf):
    owner, peer = make_user(), make_user()
    aid = _strava_activity(test_db, add_activity, owner)
    path = f"/api/activities/{aid}/{leaf}"
    assert client.post(path).status_code == 401
    assert _client_for(peer).post(path).status_code == 403
    assert strava_stub["token_for"] == []


@pytest.mark.parametrize("leaf", ("fetch-points", "resync"))
def test_strava_routes_serve_owner_and_shared_peer(client, make_user, add_activity,
                                                   test_db, strava_stub, leaf):
    owner, peer = make_user(), make_user()
    _set_sharing(test_db, owner, activities=1)
    aid = _strava_activity(test_db, add_activity, owner)
    path = f"/api/activities/{aid}/{leaf}"
    for uid in (owner, peer):
        r = _client_for(uid).post(path)
        assert r.status_code == 200, r.text
    assert set(strava_stub["token_for"]) == {owner}     # always the owner's connection


def test_only_the_owners_resync_pushes_pending_edits(client, make_user, add_activity,
                                                     test_db, strava_stub):
    owner, peer = make_user(), make_user()
    _set_sharing(test_db, owner, activities=1)
    aid = _strava_activity(test_db, add_activity, owner)
    test_db.update_activity_local(aid, owner, name="Unsent title")

    assert _client_for(peer).post(f"/api/activities/{aid}/resync").status_code == 200
    assert strava_stub["pushed"] == []
    assert test_db.get_activity(aid)["local_edited_at"]

    assert _client_for(owner).post(f"/api/activities/{aid}/resync").status_code == 200
    assert strava_stub["pushed"] == ["Unsent title"]


def test_backfill_bboxes_needs_login_and_stays_in_own_rows(client, make_user,
                                                           add_activity, test_db):
    owner, peer = make_user(), make_user()
    _strava_activity(test_db, add_activity, owner)
    assert client.post("/api/activities/backfill-bboxes").status_code == 401
    r = _client_for(peer).post("/api/activities/backfill-bboxes")
    assert (r.status_code, r.json()["remaining"]) == (200, 0)


def test_user_tokens_are_not_mirrored_to_the_shared_file(client, make_user, test_db,
                                                         tmp_path, monkeypatch):
    import app.routers.strava as strava_mod
    token_file = tmp_path / "strava_tokens.json"
    monkeypatch.setattr(strava_mod, "_tokens_path", lambda: token_file)
    uid = make_user()
    strava_mod.save_tokens({"access_token": "a", "refresh_token": "r"}, user_id=uid)
    assert not token_file.exists()
    assert strava_mod.load_tokens(uid)["access_token"] == "a"
    assert strava_mod.load_tokens(None) == {}


@pytest.fixture
def photo_activity(client, make_user, add_activity, test_db, db_path, monkeypatch):
    """An activity with one Strava photo and one user upload on disk."""
    import json
    from pathlib import Path
    monkeypatch.setenv("ASCENT_DB_PATH", db_path)
    owner = make_user()
    aid = _strava_activity(test_db, add_activity, owner)
    test_db._con.execute("UPDATE activities SET local_media_items_json=? WHERE id=?",
                         (json.dumps(["p.jpg"]), aid))
    test_db._con.commit()
    support = Path(db_path).parent / "support"
    for d, fn in ((support / "photos" / "99", "p.jpg"),
                  (support / "user_uploads" / str(aid), "u.jpg")):
        d.mkdir(parents=True)
        (d / fn).write_bytes(b"img")

    async def no_download(*a, **kw):
        return None, None, None, None
    import app.routers.photos as photos_mod
    monkeypatch.setattr(photos_mod, "_download_from_strava", no_download)
    return owner, aid


def _photo_statuses(c, aid):
    return {c.get(p).status_code for p in (
        f"/activities/{aid}/photos",
        f"/photos/{aid}/p.jpg", f"/photos/{aid}/p.jpg/download",
        f"/user-uploads/{aid}/u.jpg", f"/user-uploads/{aid}/u.jpg/download")}


def test_photos_follow_the_sharing_setting(client, make_user, test_db, photo_activity):
    owner, aid = photo_activity
    peer = make_user()
    assert _photo_statuses(client, aid) == {401}
    assert _photo_statuses(_client_for(owner), aid) == {200}
    assert _photo_statuses(_client_for(peer), aid) == {403}
    _set_sharing(test_db, owner, activities=1)
    assert _photo_statuses(_client_for(peer), aid) == {200}
    assert _photo_statuses(client, aid) == {401}        # sharing is for users, not the public


def test_activity_share_page_unlocks_only_its_own_photos(client, add_activity, test_db,
                                                         photo_activity):
    owner, aid = photo_activity
    other = add_activity(user_id=owner, name="Not shared")
    owner_c = _client_for(owner)
    token = owner_c.post(f"/activities/{aid}/publish").json()["token"]

    assert client.get(f"/activities/share/{token}").status_code == 200
    assert _photo_statuses(client, aid) == {200}
    assert client.get(f"/activities/{other}/photos").status_code == 401

    owner_c.delete(f"/activities/{aid}/publish")
    assert _photo_statuses(client, aid) == {401}        # revoked link stops working


@pytest.mark.parametrize("page", ("share", "blog"))
def test_tour_pages_unlock_photos_inside_the_attempt(client, add_activity, photo_activity,
                                                     page):
    import json
    owner, aid = photo_activity                         # 2023-11-14 UTC
    outside = add_activity(user_id=owner, name="Later", creation_time_s=1_710_000_000)
    c = _client_for(owner)
    tid = c.post("/tours/from-activities", data={
        "title": "T", "activity_ids": json.dumps([aid])}).json()["id"]
    c.post(f"/tours/{tid}/attempts",
           data={"start_date": "2023-11-14", "end_date": "2023-11-14"})
    token = c.post(f"/tours/{tid}/publish", json={}).json()["token"]

    assert client.get(f"/tours/{page}/{token}").status_code == 200
    assert _photo_statuses(client, aid) == {200}
    assert client.get(f"/activities/{outside}/photos").status_code == 401


# ── single-activity routes, segments and tours follow the sharing setting ─────

ACTIVITY_READS = ("/activities/{aid}/json", "/activities/{aid}/export/gpx",
                  "/api/activities/{aid}/ai-summary")


@pytest.mark.parametrize("path", ACTIVITY_READS)
def test_activity_reads_follow_the_sharing_setting(client, make_user, add_activity,
                                                   test_db, monkeypatch, path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")   # ai-summary checks for one
    owner, peer = make_user(), make_user()
    aid = add_activity(user_id=owner, name="Private", points=TRACK)
    test_db._con.execute("CREATE TABLE IF NOT EXISTS activity_ai_summaries "
                         "(activity_id INTEGER PRIMARY KEY, summary TEXT, summary_other TEXT)")
    test_db._con.execute("INSERT INTO activity_ai_summaries VALUES (?, 'Summary', 'Other')", (aid,))
    test_db._con.commit()
    url = path.format(aid=aid)
    assert client.get(url).status_code == 401
    assert _client_for(peer).get(url).status_code == 403
    _set_sharing(test_db, owner, activities=1)
    assert _client_for(peer).get(url).status_code == 200
    assert _client_for(owner).get(url).status_code == 200


def test_batch_gpx_export_leaves_out_unshared_activities(client, make_user, add_activity,
                                                         test_db):
    import io, zipfile
    owner, peer = make_user(), make_user()
    mine = add_activity(user_id=peer, name="Mine", points=TRACK)
    theirs = add_activity(user_id=owner, name="Theirs", points=TRACK)
    r = _client_for(peer).post("/export/gpx/batch", json={"ids": [mine, theirs]})
    assert zipfile.ZipFile(io.BytesIO(r.content)).namelist() == ["Mine.gpx"]


def test_save_as_route_needs_read_access(client, make_user, add_activity, test_db):
    owner, peer = make_user(), make_user()
    aid = add_activity(user_id=owner, name="Private", points=TRACK)
    url = f"/api/activities/{aid}/save-as-route"
    assert _client_for(peer).post(url, json={"name": "x"}).status_code == 403
    _set_sharing(test_db, owner, activities=1)
    assert _client_for(peer).post(url, json={"name": "x"}).status_code == 200


@pytest.mark.parametrize("path", ("update", "suggest-title"))
def test_owner_only_activity_writes(client, make_user, add_activity, test_db, path):
    """Sharing grants reads, never edits."""
    owner, peer = make_user(), make_user()
    _set_sharing(test_db, owner, activities=1)
    aid = add_activity(user_id=owner, name="Shared", points=TRACK)
    r = _client_for(peer).post(f"/api/activities/{aid}/{path}", json={"name": "Hacked"})
    assert r.status_code == 403
    assert test_db.get_activity(aid)["name"] == "Shared"


def test_segment_compare_reference_needs_read_access(client, make_user, add_activity,
                                                     test_db):
    owner, peer = make_user(), make_user()
    aid = add_activity(user_id=owner, name="Private", points=TRACK)
    body = {"activity_id": aid, "start_idx": 0, "end_idx": 2}
    assert client.post("/api/segment/compare", json=body).status_code == 401
    assert _client_for(peer).post("/api/segment/compare", json=body).status_code == 403


def test_best_efforts_needs_segment_and_activity_access(client, make_user, add_activity,
                                                        test_db):
    owner, peer = make_user(), make_user()
    aid = add_activity(user_id=owner, name="Private", points=TRACK)
    seg = _client_for(owner).post("/api/segments", json={
        "name": "S", "activity_id": aid, "start_idx": 0, "end_idx": 2}).json()["id"]
    url = f"/api/segments/{seg}/best-efforts?activity_id={aid}"
    assert _client_for(peer).get(url).status_code == 403
    assert _client_for(owner).get(url).status_code == 200


def _private_tour(owner_client, aid):
    import json
    return owner_client.post("/tours/from-activities", data={
        "title": "Private", "shared": "0", "activity_ids": json.dumps([aid])}).json()["id"]


def test_private_tour_details_stay_with_their_creator(client, make_user, add_activity,
                                                      test_db, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    owner, peer = make_user(), make_user()
    aid = add_activity(user_id=owner, name="Stage", points=TRACK)
    owner_c, peer_c = _client_for(owner), _client_for(peer)
    tid = _private_tour(owner_c, aid)
    sid = owner_c.get(f"/tours/{tid}").json()["stages"][0]["id"]
    test_db._con.execute("UPDATE tours SET ai_summary='Cached' WHERE id=?", (tid,))
    test_db._con.commit()

    for path in (f"/tours/{tid}/points", f"/tours/{tid}/activity-points",
                 f"/tours/{tid}/ai-summary", f"/tours/{tid}/stages/{sid}/locations",
                 f"/tours/{tid}/stages/{sid}/forecast",
                 f"/tours/{tid}/stages/{sid}/ai-summary",
                 f"/tours/{tid}/stages/{sid}/ai-advice?readonly=true"):
        assert peer_c.get(path).status_code == 404, path
    r = peer_c.post(f"/tours/{tid}/stages/{sid}/route-forecast", json={})
    assert r.status_code == 404
    assert owner_c.get(f"/tours/{tid}/points").status_code == 200


def test_another_riders_tour_results_need_their_sharing(client, make_user, add_activity,
                                                        test_db):
    import json
    owner, rider, viewer = make_user(), make_user(), make_user()
    aid = add_activity(user_id=owner, name="Stage", points=TRACK)
    owner_c = _client_for(owner)
    tid = owner_c.post("/tours/from-activities", data={
        "title": "Public", "shared": "1", "activity_ids": json.dumps([aid])}).json()["id"]
    viewer_c = _client_for(viewer)
    for path in (f"/tours/{tid}?match_user_id={rider}",
                 f"/tours/{tid}/activity-points?match_user_id={rider}"):
        assert viewer_c.get(path).status_code == 403, path
        _set_sharing(test_db, rider, activities=1)
        assert viewer_c.get(path).status_code == 200, path
        _set_sharing(test_db, rider, activities=0)


def test_tour_share_link_does_not_open_other_activities(client, make_user, add_activity,
                                                        test_db):
    import json
    owner = make_user()
    inside = add_activity(user_id=owner, name="Stage", points=TRACK)       # 2023-11-14
    outside = add_activity(user_id=owner, name="Diary", creation_time_s=1_710_000_000)
    c = _client_for(owner)
    tid = c.post("/tours/from-activities", data={
        "title": "T", "activity_ids": json.dumps([inside])}).json()["id"]
    c.post(f"/tours/{tid}/attempts",
           data={"start_date": "2023-11-14", "end_date": "2023-11-14"})
    token = c.post(f"/tours/{tid}/publish", json={}).json()["token"]
    test_db._con.execute("CREATE TABLE IF NOT EXISTS activity_ai_summaries "
                         "(activity_id INTEGER PRIMARY KEY, summary TEXT)")
    test_db._con.commit()

    assert client.get(f"/tours/share/{token}/activities/{inside}").status_code == 200
    assert client.get(f"/tours/share/{token}/activities/{outside}").status_code == 404
    assert client.post(f"/tours/share/{token}/activities/{outside}/sync").status_code == 404
