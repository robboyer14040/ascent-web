"""Period totals must not be built from pre-rounded parts.

The Summary sums the twelve monthly rows the API returns. Each row used to
arrive already rounded — distance to 0.1 mi, moving time to 0.1 h, ascent to
whole feet — so the year total carried up to twelve roundings instead of one.
That is why the Summary and the reconcile page disagreed by 0.1 mi on the same
237 activities: one summed rounded parts, the other rounded the true sum.
"""

import datetime as dt

import pytest

PDT = dt.timezone(dt.timedelta(hours=-8))

MILES_EACH   = 1.04        # rounds to 1.0 on its own
SECONDS_EACH = 3744        # 1.04 h, rounds to 1.0 on its own
CLIMB_EACH   = 100.6       # rounds to 101 on its own


def _patch(test_db, rows):
    test_db._con.executemany(
        "UPDATE activities SET seconds_from_gmt_at_sync=?, "
        "src_moving_time_s=?, src_total_climb=? WHERE id=?", rows)
    test_db._con.commit()


def _seed_one_per_month(test_db, add_activity, uid, year=2026):
    ids = [add_activity(user_id=uid, name=f"M{month}", distance_mi=MILES_EACH,
                        creation_time_s=int(dt.datetime(year, month, 12, 10, 0,
                                                        tzinfo=PDT).timestamp()))
           for month in range(1, 13)]
    _patch(test_db, [(-28800, SECONDS_EACH, CLIMB_EACH, i) for i in ids])


def test_monthly_rows_sum_to_the_true_year_total(test_db, make_user, add_activity):
    uid = make_user()
    _seed_one_per_month(test_db, add_activity, uid)

    months = test_db.get_monthly_totals(year=2026, user_id=uid)
    assert len(months) == 12

    assert sum(m["dist_mi"]  for m in months) == pytest.approx(12 * MILES_EACH, abs=1e-9)
    assert sum(m["active_h"] for m in months) == pytest.approx(12 * SECONDS_EACH / 3600, abs=1e-9)
    assert sum(m["climb_ft"] for m in months) == pytest.approx(12 * CLIMB_EACH, abs=1e-9)


def test_the_summary_total_matches_the_reconcile_total(test_db, make_user, add_activity):
    """The two views the user compared must agree to the displayed precision."""
    uid = make_user()
    _seed_one_per_month(test_db, add_activity, uid)

    summary_mi = sum(m["dist_mi"] for m in test_db.get_monthly_totals(year=2026, user_id=uid))
    reconcile  = test_db.get_strava_reconcile(uid, 2026)
    reconcile_mi = sum(a["distance_mi"] for a in reconcile["mine"])

    assert round(summary_mi, 1) == round(reconcile_mi, 1)
    assert summary_mi == pytest.approx(reconcile_mi, abs=1e-9)


def test_daily_rows_sum_to_the_true_month_total(test_db, make_user, add_activity):
    uid = make_user()
    ids = [add_activity(user_id=uid, name=f"D{day}", distance_mi=MILES_EACH,
                        creation_time_s=int(dt.datetime(2026, 4, day, 10, 0,
                                                        tzinfo=PDT).timestamp()))
           for day in range(1, 11)]
    _patch(test_db, [(-28800, SECONDS_EACH, 0, i) for i in ids])

    days = test_db.get_daily_totals_for_month(uid, 2026, 4)
    assert sum(d["dist_mi"]  for d in days) == pytest.approx(10 * MILES_EACH, abs=1e-9)
    assert sum(d["active_h"] for d in days) == pytest.approx(10 * SECONDS_EACH / 3600, abs=1e-9)


def test_yearly_rows_sum_to_the_true_all_time_total(test_db, make_user, add_activity):
    uid = make_user()
    ids = [add_activity(user_id=uid, name=str(year), distance_mi=MILES_EACH,
                        creation_time_s=int(dt.datetime(year, 6, 1, 10, 0,
                                                        tzinfo=PDT).timestamp()))
           for year in (2024, 2025, 2026)]
    _patch(test_db, [(-28800, 0, 0, i) for i in ids])

    years = test_db.get_yearly_totals(user_id=uid)
    assert sum(y["dist_mi"] for y in years) == pytest.approx(3 * MILES_EACH, abs=1e-9)


def test_averages_are_still_rounded(test_db, make_user, add_activity):
    """Only the summed fields changed; per-row averages stay tidy integers."""
    uid = make_user()
    _seed_one_per_month(test_db, add_activity, uid)
    test_db._con.execute("UPDATE activities SET src_avg_heartrate=142.7, src_avg_power=201.4")
    test_db._con.commit()

    m = test_db.get_monthly_totals(year=2026, user_id=uid)[0]
    assert m["avg_hr"] == 143
    assert m["avg_power_w"] == 201
    assert m["max_climb_ft"] == round(CLIMB_EACH)
