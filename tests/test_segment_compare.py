"""Compare feature — the /api/segment/compare matcher should find activities that
pass through the same segment and exclude ones that don't. Activities + GPS points
are inserted into a real temp DB; the endpoint runs its full spatial matching."""


def _line(base_lat, base_lon, n=10, dlat=0.001):
    """A short north-heading track: n points, ~111 m apart → ~1 km total."""
    return [(base_lat + dlat * i, base_lon) for i in range(n)]


def test_segment_compare_finds_matching_and_excludes_far(authed_client, add_activity):
    uid = authed_client.user_id
    ref_pts   = _line(40.0000, -105.0)
    match_pts = _line(40.0002, -105.0)                    # ~22 m parallel — same segment
    far_pts   = _line(41.0000, -106.0)                    # nowhere near

    ref_id   = add_activity(user_id=uid, name="Ref",   points=ref_pts)
    match_id = add_activity(user_id=uid, name="Match", points=match_pts)
    far_id   = add_activity(user_id=uid, name="Far",   points=far_pts)

    r = authed_client.post("/api/segment/compare", json={
        "activity_id": ref_id, "start_idx": 0, "end_idx": 9,
    })
    assert r.status_code == 200, r.text
    ids = [m["activity_id"] for m in r.json()["matches"]]
    assert ref_id in ids            # reference is always included
    assert match_id in ids          # the overlapping activity is found
    assert far_id not in ids        # the far-away one is excluded


def test_segment_compare_no_other_matches_returns_404(authed_client, add_activity):
    uid = authed_client.user_id
    ref_id = add_activity(user_id=uid, name="Ref", points=_line(40.0, -105.0))
    add_activity(user_id=uid, name="Far", points=_line(41.0, -106.0))

    r = authed_client.post("/api/segment/compare", json={
        "activity_id": ref_id, "start_idx": 0, "end_idx": 9,
    })
    # Only the reference passes through the segment → not enough to compare.
    assert r.status_code == 404


def test_segment_compare_explicit_candidates_are_trusted(authed_client, add_activity):
    # candidate_ids bypasses spatial filtering (lenient matching) — an explicitly
    # chosen activity is always compared.
    uid = authed_client.user_id
    ref_id  = add_activity(user_id=uid, name="Ref",  points=_line(40.0000, -105.0))
    cand_id = add_activity(user_id=uid, name="Cand", points=_line(40.0002, -105.0))

    r = authed_client.post("/api/segment/compare", json={
        "activity_id": ref_id, "start_idx": 0, "end_idx": 9,
        "candidate_ids": [cand_id],
    })
    assert r.status_code == 200, r.text
    ids = [m["activity_id"] for m in r.json()["matches"]]
    assert ref_id in ids and cand_id in ids


def test_segment_compare_spans_selected_users(authed_client, add_activity, make_user):
    # view_user_ids mirrors the user picker: another user's activity on the same
    # segment counts only while that user is selected and shares their activities.
    uid   = authed_client.user_id
    other = make_user(username="Other")
    from app.main import get_db
    get_db()._con.execute("UPDATE users SET share_activities=1 WHERE id=?", (other,))
    get_db()._con.commit()

    ref_id   = add_activity(user_id=uid,   name="Ref",   points=_line(40.0000, -105.0))
    other_id = add_activity(user_id=other, name="Other", points=_line(40.0002, -105.0))

    body = {"activity_id": ref_id, "start_idx": 0, "end_idx": 9}

    # Only me selected → the other user's ride is not a candidate (nothing to compare).
    r = authed_client.post("/api/segment/compare", json={**body, "view_user_ids": [uid]})
    assert r.status_code == 404

    # Both selected → it is.
    r = authed_client.post("/api/segment/compare",
                           json={**body, "view_user_ids": [uid, other]})
    assert r.status_code == 200, r.text
    matches = r.json()["matches"]
    assert other_id in [m["activity_id"] for m in matches]
    assert other in [m["user_id"] for m in matches]


def test_segment_compare_missing_reference_points_404(authed_client, add_activity):
    uid = authed_client.user_id
    # Activity with no GPS points at all.
    empty_id = add_activity(user_id=uid, name="NoGPS", points=None)
    r = authed_client.post("/api/segment/compare", json={
        "activity_id": empty_id, "start_idx": 0, "end_idx": 9,
    })
    assert r.status_code == 404


def test_segment_compare_skips_users_who_do_not_share(authed_client, add_activity,
                                                      make_user):
    # Selecting a user, or naming their activity, is not enough: their Settings
    # must share activities, or their rides are never candidates.
    uid   = authed_client.user_id
    other = make_user(username="Private")
    ref_id   = add_activity(user_id=uid,   name="Ref",     points=_line(40.0000, -105.0))
    other_id = add_activity(user_id=other, name="Private", points=_line(40.0002, -105.0))
    body = {"activity_id": ref_id, "start_idx": 0, "end_idx": 9}

    for extra in ({"view_user_ids": [uid, other]}, {"include_friends": True},
                  {"candidate_ids": [other_id]}):
        r = authed_client.post("/api/segment/compare", json={**body, **extra})
        matches = r.json().get("matches", []) if r.status_code == 200 else []
        assert other_id not in [m["activity_id"] for m in matches], extra
