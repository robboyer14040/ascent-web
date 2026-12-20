#!/usr/bin/env python3
"""Recalculate tour stages that were built from activities with the wrong altitude unit.

WHY
    "Define As Tour" (POST /tours/from-activities) read points.orig_altitude_cm
    as centimetres and divided by 100, but the column holds FEET. Each stage it
    built got a climb_ft about 30x too low, and route points whose alt_ft was
    scaled the same way, which flattened the elevation strip. GPX-uploaded
    stages were never affected. The code is fixed; this repairs stored stages.

HOW A STAGE IS IDENTIFIED
    Stages do not record their source, so a stage is repaired only when both hold:
      1. it starts exactly at the first valid GPS point of one of the tour
         creator's activities, and
      2. its stored climb_ft equals what the old formula gives for that activity.
    A GPX stage cannot meet (2) by chance. Stages edited since (renamed,
    reordered) are still found; distance and start point are unchanged by the bug.

USAGE
    python3 scripts/repair_tour_stage_climb.py                # dry run (read-only)
    python3 scripts/repair_tour_stage_climb.py --apply        # rewrite affected stages
    ASCENT_DB_PATH=/path/to/Ascent.ascentdb python3 scripts/repair_tour_stage_climb.py

    Back up the database before --apply. Re-running is safe: repaired stages no
    longer match the old formula, so they are skipped.

    Cached AI tour/stage summaries and advice quoted the old climb. The script
    lists the tours involved; regenerate their summaries from the tour page.
"""
import argparse
import os
import sqlite3
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from app.routers.tours import _VALID_GPS, _compute_route_stats, FT_TO_M  # noqa: E402

TOLERANCE_FT = 0.5


def _track_ft(con, activity_id):
    return [(r[0], r[1], r[2] or 0) for r in con.execute(
        f"SELECT latitude_e7, longitude_e7, orig_altitude_cm FROM points "
        f"WHERE track_id=? AND {_VALID_GPS} "
        f"ORDER BY wall_clock_delta_s ASC, active_time_delta_s ASC", (activity_id,))]


def _starts_by_point(con, owner):
    """{(lat, lon): [activity_id, ...]} keyed by each of the owner's activities'
    first valid point. One indexed lookup per activity (points is far too large
    to scan once per stage)."""
    starts = {}
    for (aid,) in con.execute("SELECT id FROM activities WHERE user_id=?", (owner,)):
        row = con.execute(
            f"SELECT latitude_e7, longitude_e7 FROM points WHERE track_id=? AND {_VALID_GPS} "
            f"ORDER BY wall_clock_delta_s ASC, active_time_delta_s ASC LIMIT 1", (aid,)).fetchone()
        if row:
            starts.setdefault((row[0], row[1]), []).append(aid)
    return starts


def find_affected(con):
    """Yield (stage_id, tour_id, stage_name, activity_id, old_climb, new_stats)."""
    stages = con.execute(
        "SELECT s.id, s.tour_id, s.name, s.climb_ft, s.start_lat, s.start_lon, t.created_by "
        "FROM tour_stages s JOIN tours t ON t.id = s.tour_id "
        "WHERE s.start_lat IS NOT NULL ORDER BY s.tour_id, s.stage_num").fetchall()
    starts = {}
    for sid, tid, name, climb, lat, lon, owner in stages:
        if owner not in starts:
            starts[owner] = _starts_by_point(con, owner)
        for aid in starts[owner].get((lat, lon), []):
            track = _track_ft(con, aid)
            if len(track) < 2 or (track[0][0], track[0][1]) != (lat, lon):
                continue
            old = _compute_route_stats([(a, b, ft / 100.0) for a, b, ft in track])
            if abs(old["climb_ft"] - climb) > TOLERANCE_FT:
                continue
            new = _compute_route_stats([(a, b, ft * FT_TO_M) for a, b, ft in track])
            yield sid, tid, name, aid, climb, new
            break


def repair(con, stage_id, new):
    con.execute("UPDATE tour_stages SET climb_ft=? WHERE id=?", (new["climb_ft"], stage_id))
    con.execute("DELETE FROM tour_stage_points WHERE stage_id=?", (stage_id,))
    con.executemany(
        "INSERT INTO tour_stage_points (stage_id, seq, lat, lon, alt_ft) VALUES (?,?,?,?,?)",
        [(stage_id, i, lat, lon, alt) for i, (lat, lon, alt) in enumerate(new["points"])])


def run(db_path, apply=False, out=print):
    uri = f"file:{db_path}" + ("" if apply else "?mode=ro")
    con = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        found = list(find_affected(con))
        for sid, tid, name, aid, old, new in found:
            out(f"tour {tid} stage {sid} '{name}' (activity {aid}): "
                f"climb {old:.0f} ft -> {new['climb_ft']:.0f} ft")
        if apply and found:
            with con:
                for sid, _tid, _n, _aid, _old, new in found:
                    repair(con, sid, new)
        tours = sorted({f[1] for f in found})
        verb = "Repaired" if apply else "Would repair"
        out(f"{verb} {len(found)} stage(s) in tour(s) {tours or 'none'}."
            + ("" if apply or not found else " Run with --apply to write."))
        return found
    finally:
        con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--apply", action="store_true", help="write the fixes (default: dry run)")
    ap.add_argument("--db", default=os.environ.get("ASCENT_DB_PATH"), help="database path")
    args = ap.parse_args()
    if not args.db:
        sys.exit("Set ASCENT_DB_PATH or pass --db")
    run(args.db, apply=args.apply)
