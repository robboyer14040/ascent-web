"""Summary buckets must use the athlete's local wall-clock day, not UTC.

An evening ride in UTC-8 is already the next day in UTC. Bucketing by UTC moved
it onto the following calendar day, which both mis-dated it and collapsed two
genuinely separate days into one (under-counting Active Days).
"""

import datetime as dt
import sqlite3

PDT = dt.timezone(dt.timedelta(hours=-8))


def _epoch(y, mo, d, h, mi, tz):
    return int(dt.datetime(y, mo, d, h, mi, tzinfo=tz).timestamp())


def _set_offset(db, activity_id, offset_s):
    con = sqlite3.connect(db.path, timeout=30)
    try:
        con.execute("UPDATE activities SET seconds_from_gmt_at_sync = ? WHERE id = ?",
                    (offset_s, activity_id))
        con.commit()
    finally:
        con.close()


def _add_local(test_db, add_activity, uid, y, mo, d, h, mi, tz, **kw):
    """Insert an activity that happened at the given LOCAL wall-clock time."""
    offset = int(tz.utcoffset(None).total_seconds())
    aid = add_activity(user_id=uid, creation_time_s=_epoch(y, mo, d, h, mi, tz), **kw)
    _set_offset(test_db, aid, offset)
    return aid


def test_evening_ride_counts_on_its_local_day(test_db, make_user, add_activity):
    """A 16:12 PDT ride on Apr 2 is Apr 3 in UTC — it must still land on Apr 2."""
    uid = make_user()
    _add_local(test_db, add_activity, uid, 2026, 4, 2, 16, 12, PDT,
               name="Evening", distance_mi=5.0)

    days = {d["day"]: d for d in test_db.get_daily_totals(uid, "2026-03-30")}
    assert days["2026-04-02"]["count"] == 1, "evening ride fell off its own day"
    assert days["2026-04-03"]["count"] == 0
    assert days["2026-04-02"]["dist_mi"] == 5.0


def test_two_local_days_do_not_collapse_into_one(test_db, make_user, add_activity):
    """The reported symptom: two rides on different days shown on the same day."""
    uid = make_user()
    # Both of these are 2026-04-03 in UTC, but they are different local days.
    _add_local(test_db, add_activity, uid, 2026, 4, 2, 16, 12, PDT,
               name="Thu evening", distance_mi=5.0)
    _add_local(test_db, add_activity, uid, 2026, 4, 3, 9, 0, PDT,
               name="Fri morning", distance_mi=7.0)

    days = {d["day"]: d for d in test_db.get_daily_totals(uid, "2026-03-30")}
    assert days["2026-04-02"]["count"] == 1
    assert days["2026-04-03"]["count"] == 1, "two separate days collapsed onto one"

    # ...and Active Days must therefore count 2, not 1.
    months = {m["month"]: m for m in test_db.get_monthly_totals(user_id=uid)}
    assert months["2026-04"]["active_days"] == 2
    assert months["2026-04"]["count"] == 2


def test_month_boundary_uses_local_day(test_db, make_user, add_activity):
    """18:00 PDT on Apr 30 is May 1 in UTC — it belongs to April."""
    uid = make_user()
    _add_local(test_db, add_activity, uid, 2026, 4, 30, 18, 0, PDT,
               name="Last of April", distance_mi=11.0)

    months = {m["month"]: m for m in test_db.get_monthly_totals(user_id=uid)}
    assert "2026-04" in months, "end-of-month evening ride slid into the next month"
    assert months["2026-04"]["dist_mi"] == 11.0
    assert "2026-05" not in months


def test_year_boundary_uses_local_day(test_db, make_user, add_activity):
    """19:00 PST on Dec 31 2025 is Jan 1 2026 in UTC — it belongs to 2025."""
    uid = make_user()
    _add_local(test_db, add_activity, uid, 2025, 12, 31, 19, 0, PDT,
               name="NYE", distance_mi=9.0)

    years = {y["year"]: y for y in test_db.get_yearly_totals(user_id=uid)}
    assert "2025" in years and "2026" not in years
    assert years["2025"]["dist_mi"] == 9.0
    # The year dropdown and the year filter must agree with the buckets
    assert test_db.get_years(user_id=uid) == [2025]
    assert len(test_db.get_activities(year=2025, user_id=uid)) == 1
    assert len(test_db.get_activities(year=2026, user_id=uid)) == 0


def test_daily_month_view_agrees_with_week_view(test_db, make_user, add_activity):
    """get_daily_totals_for_month must place it on the same day as the week view."""
    uid = make_user()
    _add_local(test_db, add_activity, uid, 2026, 4, 2, 16, 12, PDT,
               name="Evening", distance_mi=5.0)

    month_days = {d["day"]: d for d in test_db.get_daily_totals_for_month(uid, 2026, 4)}
    week_days  = {d["day"]: d for d in test_db.get_daily_totals(uid, "2026-03-30")}
    assert month_days["2026-04-02"]["count"] == week_days["2026-04-02"]["count"] == 1


def test_unknown_offset_falls_back_to_utc(test_db, make_user, add_activity):
    """A nonsense offset must be ignored, not shift the activity by days."""
    uid = make_user()
    aid = add_activity(user_id=uid, name="Weird", distance_mi=3.0,
                       creation_time_s=_epoch(2026, 4, 2, 12, 0, dt.timezone.utc))
    _set_offset(test_db, aid, 999_999)          # outside the valid ±14h range

    days = {d["day"]: d for d in test_db.get_daily_totals(uid, "2026-03-30")}
    assert days["2026-04-02"]["count"] == 1


def test_overall_totals_start_on_the_earliest_local_day(test_db, make_user, add_activity):
    """The Summary header's "since" date is the first activity's local day."""
    uid, other = make_user(), make_user()
    _add_local(test_db, add_activity, uid, 2019, 6, 1, 9, 0, PDT, name="Later")
    _add_local(test_db, add_activity, uid, 2014, 3, 25, 18, 30, PDT, name="First")  # Mar 26 UTC
    _add_local(test_db, add_activity, other, 2010, 1, 1, 9, 0, PDT, name="Not mine")
    assert test_db.get_dashboard_stats(user_id=uid)["first_activity_date"] == dt.date(2014, 3, 25)


def test_summary_header_shows_since_date(authed_client, test_db, add_activity):
    uid = authed_client.user_id
    assert "Overall Totals</h2>" in authed_client.get("/").text        # no activities yet
    _add_local(test_db, add_activity, uid, 2014, 3, 25, 10, 0, PDT, name="First")
    assert "Overall Totals (since Mar 25, 2014)</h2>" in authed_client.get("/").text
