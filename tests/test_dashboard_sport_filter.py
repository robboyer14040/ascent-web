"""Summary-page sport filter: the `types` param scopes the dashboard stats.

Covers both ways an activity's sport is stored — the `local_sport_type` column
and the flat `attributes_json` ["activity", "<type>"] array — since the filter
has to match either.
"""

import sqlite3
import datetime as _dt


TS = 1_700_000_000                                   # 2023-11-14 22:13:20 UTC
DAY = _dt.datetime.fromtimestamp(TS, _dt.timezone.utc).date()
WEEK_START = (DAY - _dt.timedelta(days=DAY.weekday())).isoformat()


def _attrs(**kw):
    """attributes_json is a flat [k, v, k, v, ...] array, not an object."""
    out = []
    for k, v in kw.items():
        out += [k, v]
    return out


def _set_sport_column(db, activity_id, sport):
    con = sqlite3.connect(db.path, timeout=30)
    try:
        con.execute("UPDATE activities SET local_sport_type = ? WHERE id = ?",
                    (sport, activity_id))
        con.commit()
    finally:
        con.close()


def _seed(test_db, add_activity, uid):
    """One Ride, one GravelRide, one Run — 10 / 20 / 40 mi respectively."""
    add_activity(user_id=uid, name="Road", distance_mi=10.0, creation_time_s=TS,
                 attrs=_attrs(activity="Ride"))
    gravel = add_activity(user_id=uid, name="Gravel", distance_mi=20.0, creation_time_s=TS,
                          attrs=_attrs(activity="GravelRide"))
    # Exercise the column path too, not just attributes_json
    _set_sport_column(test_db, gravel, "GravelRide")
    add_activity(user_id=uid, name="Jog", distance_mi=40.0, creation_time_s=TS,
                 attrs=_attrs(activity="Run"))


def test_daily_totals_filter_by_type(test_db, authed_client, add_activity):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    def total(url):
        r = authed_client.get(url)
        assert r.status_code == 200, r.text
        return sum(d["dist_mi"] for d in r.json())

    base = f"/api/stats/daily?week_start={WEEK_START}"
    assert total(base) == 70.0                             # no filter → all types
    assert total(base + "&types=Ride") == 10.0
    assert total(base + "&types=GravelRide") == 20.0       # matched via column
    assert total(base + "&types=Ride,GravelRide") == 30.0  # multi-select unions
    assert total(base + "&types=Swim") == 0.0              # no such activities
    assert total(base + "&types=") == 70.0                 # empty → all types


def test_daily_month_monthly_yearly_filter_by_type(test_db, authed_client, add_activity):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    for url in (f"/api/stats/daily-month?year={DAY.year}&month={DAY.month}",
                f"/api/stats/monthly?year={DAY.year}",
                "/api/stats/yearly"):
        sep = "&" if "?" in url else "?"
        all_r  = authed_client.get(url)
        some_r = authed_client.get(f"{url}{sep}types=Ride,GravelRide")
        assert all_r.status_code == 200 and some_r.status_code == 200, url
        assert sum(d["dist_mi"] for d in all_r.json())  == 70.0, url
        assert sum(d["dist_mi"] for d in some_r.json()) == 30.0, url


def test_recent_activities_filter_by_type(test_db, authed_client, add_activity):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    r = authed_client.get("/api/stats/recent?limit=15&types=Run")
    assert r.status_code == 200
    names = [a["name"] for a in r.json()]
    assert names == ["Jog"]

    r = authed_client.get("/api/stats/recent?limit=15")
    assert len(r.json()) == 3


def test_fingerprint_and_hre_accept_types(test_db, authed_client, add_activity):
    """Both follow the dashboard filter; assert they stay 200 and narrow."""
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    r = authed_client.get(f"/api/stats/fingerprint?year={DAY.year}&types=Ride&skip_zones=true")
    assert r.status_code == 200, r.text

    r = authed_client.get(f"/api/stats/fingerprint?year={DAY.year}&types=Swim&skip_zones=true")
    assert r.status_code == 200 and r.json()["has_data"] is False

    r = authed_client.get(f"/api/stats/hre?year={DAY.year}&types=Ride")
    assert r.status_code == 200, r.text


def test_zones_and_missing_points_accept_types(test_db, authed_client, add_activity):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    r = authed_client.get(f"/api/stats/zones?week_start={WEEK_START}&types=Ride,GravelRide")
    assert r.status_code == 200, r.text
    assert "hr_zones_min" in r.json()

    r = authed_client.get(f"/api/stats/missing-points?week_start={WEEK_START}&types=Ride")
    assert r.status_code == 200, r.text
    assert "activity_ids" in r.json()


def test_dashboard_renders_sport_selector(test_db, authed_client, add_activity):
    """The dropdown is populated from the user's own activity types."""
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    html = authed_client.get("/").text
    assert 'id="sportSel"' in html
    assert "All activity types" in html
    for t in ("Ride", "GravelRide", "Run"):
        assert f'class="sport-chk" value="{t}"' in html


def test_single_activity_type_filter_still_works(test_db, authed_client, add_activity):
    """Regression: the Activities page passes one `activity_type` string, which now
    shares the sport-filter SQL with the dashboard's multi-select."""
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid)

    assert test_db.count_activities(user_id=uid) == 3
    assert test_db.count_activities(activity_type="Ride", user_id=uid) == 1
    assert test_db.count_activities(activity_type="GravelRide", user_id=uid) == 1
    assert test_db.count_activities(activity_type="Swim", user_id=uid) == 0

    names = [a["name"] for a in test_db.get_activities(activity_type="Run", user_id=uid)]
    assert names == ["Jog"]

    r = authed_client.get("/activities/list?activity_type=Run")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert [a["name"] for a in body["activities"]] == ["Jog"]
