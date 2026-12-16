"""An activity may never be written without an owner.

A row with user_id=NULL is invisible to every per-user query: it vanishes from
the activity list and from every total, while still holding the Strava id. Two
2026 rides (90.2 mi) were lost this way. Gating the sync route was not enough —
the route is one caller, so the refusal belongs at the insert.
"""

import pytest

from app.strava_importer import StravaImporter


SUMMARY = {
    "id": 991, "name": "Ownerless", "distance": 16093.44, "moving_time": 3600,
    "start_date": "2026-05-02T10:00:00Z", "start_date_local": "2026-05-02T03:00:00Z",
    "sport_type": "Ride", "type": "Ride",
}


def test_insert_without_a_user_is_refused(test_db, make_user):
    imp = StravaImporter(test_db.path)
    with pytest.raises(ValueError, match="requires user_id"):
        imp.insert_activity_summary(dict(SUMMARY))


def test_insert_with_a_user_still_works(test_db, make_user):
    uid = make_user()
    imp = StravaImporter(test_db.path)
    row_id = imp.insert_activity_summary(dict(SUMMARY), user_id=uid)
    assert row_id
    owner = test_db._con.execute(
        "SELECT user_id FROM activities WHERE id=?", (row_id,)).fetchone()[0]
    assert owner == uid


def test_the_legacy_alias_forwards_the_owner(test_db, make_user):
    """It used to drop user_id entirely, so any revived caller made orphans."""
    uid = make_user()
    imp = StravaImporter(test_db.path)
    row_id = imp.insert_activity(dict(SUMMARY), None, None, None, user_id=uid)
    owner = test_db._con.execute(
        "SELECT user_id FROM activities WHERE id=?", (row_id,)).fetchone()[0]
    assert owner == uid

    with pytest.raises(ValueError, match="requires user_id"):
        imp.insert_activity(dict(SUMMARY), None, None, None)


@pytest.mark.anyio
async def test_sync_refuses_before_spending_strava_quota(test_db):
    """The guard fires ahead of the first API call, not part-way through."""
    imp = StravaImporter(test_db.path)
    with pytest.raises(ValueError, match="requires user_id"):
        async for _ in imp.sync("token"):
            pass


@pytest.fixture
def anyio_backend():
    return "asyncio"


# ── repairing the rows that already exist ────────────────────────────────────

def test_adopt_claims_only_ownerless_rows(test_db, make_user, add_activity):
    mine, other = make_user(), make_user()
    orphan = add_activity(user_id=mine, name="Drone Testing", distance_mi=36.5)
    theirs = add_activity(user_id=other, name="Theirs", distance_mi=12.0)
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=1, user_id=NULL WHERE id=?", (orphan,))
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=2 WHERE id=?", (theirs,))
    test_db._con.commit()

    adopted = test_db.adopt_orphan_activities(mine, ["1", "2"])

    assert adopted == 1, "only the ownerless row may be claimed"
    rows = dict(test_db._con.execute(
        "SELECT id, user_id FROM activities WHERE id IN (?,?)", (orphan, theirs)).fetchall())
    assert rows[orphan] == mine
    assert rows[theirs] == other, "another user's activity must never be taken"


def test_adopt_is_safe_to_repeat(test_db, make_user, add_activity):
    mine = make_user()
    orphan = add_activity(user_id=mine, name="Orphan", distance_mi=9.0)
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=7, user_id=NULL WHERE id=?", (orphan,))
    test_db._con.commit()

    assert test_db.adopt_orphan_activities(mine, ["7"]) == 1
    assert test_db.adopt_orphan_activities(mine, ["7"]) == 0


def test_adopt_with_nothing_to_do_is_a_noop(test_db, make_user):
    assert test_db.adopt_orphan_activities(make_user(), []) == 0


def test_adopted_row_rejoins_the_year_total(test_db, make_user, add_activity):
    """The point of the repair: the miles come back."""
    uid = make_user()
    kept = add_activity(user_id=uid, name="Counted", distance_mi=20.0,
                        creation_time_s=1_775_000_000)
    orphan = add_activity(user_id=uid, name="Orphan", distance_mi=53.66,
                          creation_time_s=1_775_100_000)
    test_db._con.execute(
        "UPDATE activities SET strava_activity_id=5, user_id=NULL WHERE id=?", (orphan,))
    test_db._con.commit()

    before = sum(r["dist_mi"] for r in test_db.get_yearly_totals(user_id=uid))
    test_db.adopt_orphan_activities(uid, ["5"])
    after = sum(r["dist_mi"] for r in test_db.get_yearly_totals(user_id=uid))

    # Tolerance, not equality: the yearly total rounds each row's miles to 0.1
    # before summing, which is a separate (and much smaller) inaccuracy.
    assert after - before == pytest.approx(53.66, abs=0.05)
