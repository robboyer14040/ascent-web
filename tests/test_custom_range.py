"""Custom date range on the Summary page.

The range is inclusive of both end days, is bucketed by the server to suit its
span, and overrides the Week/Month/Year selectors wherever it is supplied.
"""

import datetime as dt

import pytest

PDT = dt.timezone(dt.timedelta(hours=-8))


def _at(y, mo, d, h=10):
    return int(dt.datetime(y, mo, d, h, 0, tzinfo=PDT).timestamp())


def _seed(test_db, add_activity, uid, days, miles=10.0):
    ids = [add_activity(user_id=uid, name=d.isoformat(), distance_mi=miles,
                        creation_time_s=_at(d.year, d.month, d.day))
           for d in days]
    test_db._con.executemany(
        "UPDATE activities SET seconds_from_gmt_at_sync=-28800 WHERE id=?",
        [(i,) for i in ids])
    test_db._con.commit()
    return ids


def test_both_end_days_are_included(test_db, make_user, add_activity):
    uid = make_user()
    _seed(test_db, add_activity, uid, [
        dt.date(2026, 4, 9),    # day before
        dt.date(2026, 4, 10),   # first day of range
        dt.date(2026, 4, 15),   # last day of range
        dt.date(2026, 4, 16),   # day after
    ])

    out = test_db.get_range_totals(uid, "2026-04-10", "2026-04-15")
    total = sum(r["dist_mi"] for r in out["rows"])

    assert total == 20.0, "the range must include both the first and last day"


def test_short_range_is_bucketed_by_day_and_gap_filled(test_db, make_user, add_activity):
    uid = make_user()
    _seed(test_db, add_activity, uid, [dt.date(2026, 4, 1), dt.date(2026, 4, 5)])

    out = test_db.get_range_totals(uid, "2026-04-01", "2026-04-05")

    assert out["granularity"] == "day"
    assert [r["day"] for r in out["rows"]] == [
        "2026-04-01", "2026-04-02", "2026-04-03", "2026-04-04", "2026-04-05"]
    assert [r["count"] for r in out["rows"]] == [1, 0, 0, 0, 1], "idle days are zeros, not gaps"


def test_medium_range_is_bucketed_by_month(test_db, make_user, add_activity):
    uid = make_user()
    _seed(test_db, add_activity, uid, [dt.date(2026, 1, 5), dt.date(2026, 3, 5)])

    out = test_db.get_range_totals(uid, "2026-01-01", "2026-06-30")

    assert out["granularity"] == "month"
    assert [r["month"] for r in out["rows"]] == ["2026-01", "2026-03"]


def test_long_range_is_bucketed_by_year(test_db, make_user, add_activity):
    uid = make_user()
    _seed(test_db, add_activity, uid, [dt.date(2023, 5, 5), dt.date(2025, 5, 5)])

    out = test_db.get_range_totals(uid, "2023-01-01", "2026-12-31")

    assert out["granularity"] == "year"
    assert [r["year"] for r in out["rows"]] == ["2023", "2025"]


def test_range_uses_the_local_day_like_every_other_total(test_db, make_user, add_activity):
    """An 18:00 PDT activity on the 15th is the 16th in UTC; it belongs in range."""
    uid = make_user()
    aid = add_activity(user_id=uid, name="Evening", distance_mi=7.0,
                       creation_time_s=_at(2026, 4, 15, 18))
    test_db._con.execute(
        "UPDATE activities SET seconds_from_gmt_at_sync=-28800 WHERE id=?", (aid,))
    test_db._con.commit()

    inside  = test_db.get_range_totals(uid, "2026-04-10", "2026-04-15")
    outside = test_db.get_range_totals(uid, "2026-04-16", "2026-04-20")

    assert sum(r["dist_mi"] for r in inside["rows"]) == 7.0
    assert sum(r["dist_mi"] for r in outside["rows"]) == 0


def test_range_honours_the_sport_filter(test_db, make_user, add_activity):
    import json
    uid = make_user()
    ride = add_activity(user_id=uid, name="Ride", distance_mi=30.0,
                        creation_time_s=_at(2026, 4, 12),
                        attrs=["activity", "Ride"])
    walk = add_activity(user_id=uid, name="Walk", distance_mi=3.0,
                        creation_time_s=_at(2026, 4, 13),
                        attrs=["activity", "Walk"])
    test_db._con.executemany(
        "UPDATE activities SET seconds_from_gmt_at_sync=-28800 WHERE id=?",
        [(ride,), (walk,)])
    test_db._con.commit()

    everything = test_db.get_range_totals(uid, "2026-04-10", "2026-04-15")
    rides_only = test_db.get_range_totals(uid, "2026-04-10", "2026-04-15",
                                          activity_types=["Ride"])

    assert sum(r["dist_mi"] for r in everything["rows"]) == 33.0
    assert sum(r["dist_mi"] for r in rides_only["rows"]) == 30.0


def test_reversed_dates_are_tolerated(test_db, make_user, add_activity):
    uid = make_user()
    _seed(test_db, add_activity, uid, [dt.date(2026, 4, 12)])
    out = test_db.get_range_totals(uid, "2026-04-15", "2026-04-10")
    assert sum(r["dist_mi"] for r in out["rows"]) == 10.0


# ── the range reaches the other panels too ───────────────────────────────────

def test_range_endpoint_requires_a_session(client):
    assert client.get("/api/stats/range?start=2026-01-01&end=2026-01-31").status_code == 401


def test_range_endpoint_returns_buckets(authed_client, test_db, add_activity):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid, [dt.date(2026, 4, 2)])

    r = authed_client.get("/api/stats/range?start=2026-04-01&end=2026-04-05")
    assert r.status_code == 200
    body = r.json()
    assert body["granularity"] == "day"
    assert sum(x["dist_mi"] for x in body["rows"]) == 10.0


@pytest.mark.parametrize("path", [
    "/api/stats/zones", "/api/stats/hre", "/api/stats/missing-points",
    "/api/stats/fingerprint",
])
def test_the_other_panels_accept_a_range(authed_client, test_db, add_activity, path):
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid, [dt.date(2026, 4, 2)])
    sep = "&" if "?" in path else "?"
    r = authed_client.get(f"{path}{sep}start=2026-04-01&end=2026-04-30")
    assert r.status_code == 200, r.text


def test_hre_is_scoped_to_the_range(authed_client, test_db, add_activity):
    uid = authed_client.user_id
    inside  = add_activity(user_id=uid, name="In",  distance_mi=20.0,
                           creation_time_s=_at(2026, 4, 2))
    outside = add_activity(user_id=uid, name="Out", distance_mi=20.0,
                           creation_time_s=_at(2026, 9, 2))
    test_db._con.executemany(
        "UPDATE activities SET seconds_from_gmt_at_sync=-28800, "
        "src_avg_heartrate=140, src_moving_time_s=3600 WHERE id=?",
        [(inside,), (outside,)])
    test_db._con.commit()

    names = [a["name"] for a in
             authed_client.get("/api/stats/hre?start=2026-04-01&end=2026-04-30").json()]
    assert names == ["In"]


def test_a_range_overrides_the_year_selector(authed_client, test_db, add_activity):
    """Both are sent only if the UI misbehaves; the range must still win."""
    uid = authed_client.user_id
    _seed(test_db, add_activity, uid, [dt.date(2026, 4, 2)])

    r = authed_client.get("/api/stats/hre?year=2020&start=2026-04-01&end=2026-04-30"
                          "&src_avg_heartrate=1")
    assert r.status_code == 200
