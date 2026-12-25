"""
db.py — SQLite access layer for the Ascent .db file.

ACTUAL SCHEMA (from inspect_db.py output):

  activities (801 rows):
    id, uuid, name, creation_time_s, creation_time_override_s,
    distance_mi, weight_lb, altitude_smooth_factor, equipment_weight_lb,
    device_total_time_s, moving_speed_only, has_distance_data,
    attributes_json,   ← JSON blob with ALL activity metadata
    markers_json, override_json, seconds_from_gmt_at_sync, time_zone,
    flags, device_id, firmware_version, photo_urls_json,
    strava_activity_id,
    src_distance, src_max_speed, src_avg_heartrate, src_max_heartrate,
    src_avg_temperature, src_max_elevation, src_min_elevation,
    src_avg_power, src_max_power, src_avg_cadence, src_total_climb,
    src_kilojoules, src_elapsed_time_s, src_moving_time_s,
    local_media_items_json, points_saved, points_count

  points (372,399 rows):
    id, track_id, wall_clock_delta_s, active_time_delta_s,
    latitude_e7, longitude_e7,   ← already degrees (not ×1e7!)
    orig_altitude_cm,            ← feet (despite the name)
    heartrate_bpm, cadence_rpm,
    temperature_c10,             ← tenths of °F (NOT °C! 60.8 = 60.8°F in Santa Cruz)
    speed_mps, power_w, orig_distance_m, flags

  laps (0 rows currently): track_id, lap_index, start_time_delta_s, ...
  meta (1 row): uuid_s, startDate_s, endDate_s, lastSyncTime_s, totalTracks

attributes_json keys (from tableInfo_json in meta):
  name, notes, weather, location, effort, disposition, activity (type),
  equipment, keyword1, keyword2, custom, computer, device,
  avgHeartRate, maxHeartRate, avgCadence, maxCadence,
  avgSpeed, maxSpeed, avgMovingSpeed, avgPace, avgMovingPace,
  totalClimb, totalDescent, rateOfClimb, rateOfDescent,
  avgPower, maxPower, work, calories, sufferScore,
  avgTemperature, maxTemperature, minTemperature,
  avgAltitude, maxAltitude, minAltitude, avgGradient, maxGradient, minGradient,
  durationAsFloat, movingDurationAsFloat, distance,
  firmwareVersion, eventType, ...

Unit notes:
  distance_mi         → miles (stored directly)
  src_distance        → miles
  orig_altitude_cm    → feet already (× 0.3048 for metres)
  speed_mps           → mph: × 2.23694
  temperature_c10     → tenths of °F → °F: ÷ 10
  orig_distance_m     → metres (cumulative within track)
  src_total_climb     → feet (Strava stores in metres but Ascent converts)
  attributes avgHeartRate etc → stored as float strings or numbers in JSON
"""

import copy
import sqlite3
import json
import math
import os
from typing import Optional, Optional

# ── unit helpers ──────────────────────────────────────────────────────────────
# Column names in the DB are MISLEADING — actual stored units per TrackPointStore.m:
#   orig_altitude_cm → FEET (not cm)     BAD_ALTITUDE = 1_000_000
#   orig_distance_m  → MILES (not m)     BAD_DISTANCE  = 1_000_000
#   temperature_c10  → tenths of °F (not °C×10)
#   latitude_e7      → degrees (not ×1e7)
#   longitude_e7     → degrees (not ×1e7)
#   speed_mps        → m/s (correct)
#   BAD_LATLON = 999.0
CM_TO_FT   = 1.0        # orig_altitude_cm stores feet directly
MPS_TO_MPH = 2.23694
M_TO_MILES = 1.0 / 1609.344

def cm_to_ft(cm):
    if cm is None: return None
    return cm * CM_TO_FT

def mps_to_mph(mps):
    if mps is None: return None
    return mps * MPS_TO_MPH

def f10_to_f(f10):
    """Tenths of °F → °F"""
    if f10 is None: return None
    return f10 / 10.0

def secs_to_hms(secs):
    if not secs: return "—"
    secs = int(secs)
    h = secs // 3600
    m = (secs % 3600) // 60
    s = secs % 60
    return f"{h}:{m:02d}:{s:02d}"

def pace_str(speed_mph):
    """mph → min/mile string"""
    if not speed_mph or speed_mph <= 0: return "—"
    mins = 60.0 / speed_mph
    m = int(mins)
    s = int((mins - m) * 60)
    return f"{m}:{s:02d}/mi"

def safe_float(v, default=0.0):
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default

def safe_int(v, default=0):
    try:
        return int(v) if v is not None else default
    except (TypeError, ValueError):
        return default


# ── attributes_json parser ────────────────────────────────────────────────────
# Maps the JSON keys in attributes_json to canonical field names.
# The JSON is stored as a flat dict: {"name": "My Ride", "avgHeartRate": 142.0, ...}

ATTR_KEYS = [
    "name", "notes", "weather", "location", "effort", "disposition",
    "activity",       # activity type (Run, Ride, etc.)
    "equipment", "keyword1", "keyword2", "custom", "computer", "device",
    "eventType", "firmwareVersion",
    # computed stats stored in attributes
    "avgHeartRate", "maxHeartRate",
    "avgCadence", "maxCadence",
    "avgSpeed", "maxSpeed", "avgMovingSpeed",
    "avgPace", "avgMovingPace",
    "totalClimb", "totalDescent", "rateOfClimb", "rateOfDescent",
    "avgPower", "maxPower", "work", "calories", "sufferScore",
    "avgTemperature", "maxTemperature", "minTemperature",
    "avgAltitude", "maxAltitude", "minAltitude",
    "avgGradient", "maxGradient", "minGradient",
    "durationAsFloat", "movingDurationAsFloat", "distance",
]

def parse_attrs(json_str: Optional[str]) -> dict:
    """
    Parse the attributes_json blob into a flat dict.

    Ascent stores attributes as a flat JSON array of alternating key/value pairs
    (from NSMutableArray serialization):
        ["name", "My Ride", "avgHeartRate", 142.0, "activity", "Ride", ...]

    Convert to: {"name": "My Ride", "avgHeartRate": 142.0, "activity": "Ride", ...}
    """
    if not json_str:
        return {}
    try:
        data = json.loads(json_str)
        if isinstance(data, dict):
            return data  # already a dict (shouldn't happen but handle it)
        if isinstance(data, list) and len(data) % 2 == 0:
            return dict(zip(data[::2], data[1::2]))
        if isinstance(data, list):
            # odd-length fallback: zip truncates to shorter
            return dict(zip(data[::2], data[1::2]))
        return {}
    except Exception:
        return {}


def build_activity(row: sqlite3.Row) -> dict:
    """
    Convert a raw activities row into a display-ready dict.
    Merges attributes_json fields and applies unit conversions.
    """
    d = dict(row)
    attrs = parse_attrs(d.get("attributes_json"))

    # ── identity ──────────────────────────────────────────────────────────
    a = {
        "id":               d["id"],
        "uuid":             d.get("uuid"),
        "start_time":       d.get("creation_time_override_s") or d.get("creation_time_s"),
        "strava_activity_id": d.get("strava_activity_id"),
        "rwgps_trip_id":    d.get("rwgps_trip_id"),
        "source":           d.get("source"),
        "points_saved":     d.get("points_saved", 0),
        "points_count":     d.get("points_count", 0),
        "flags":            d.get("flags", 0),
        "time_zone":        d.get("time_zone"),
        "seconds_from_gmt": d.get("seconds_from_gmt_at_sync", 0),
    }

    # ── name / text ───────────────────────────────────────────────────────
    a["name"]          = attrs.get("name") or d.get("name") or "(unnamed)"
    a["notes"]         = attrs.get("notes", "")
    a["weather"]       = attrs.get("weather", "")
    a["location"]      = attrs.get("location", "")
    a["effort"]        = attrs.get("effort", "")
    a["disposition"]   = attrs.get("disposition", "")
    a["activity_type"] = attrs.get("activity", "")
    a["equipment"]     = attrs.get("equipment", "")
    a["keyword1"]      = attrs.get("keyword1", "")
    a["keyword2"]      = attrs.get("keyword2", "")
    a["custom"]        = attrs.get("custom", "")
    a["computer"]      = attrs.get("computer", "")
    a["device"]        = attrs.get("device", "")
    a["event_type"]    = attrs.get("eventType", "")

    # ── distance ──────────────────────────────────────────────────────────
    dist_mi = safe_float(d.get("distance_mi")) or safe_float(attrs.get("distance")) or safe_float(d.get("src_distance"))
    a["distance_mi"] = round(dist_mi, 2)
    a["distance_km"] = round(dist_mi * 1.60934, 2)

    # ── duration ─────────────────────────────────────────────────────────
    duration_s     = safe_float(attrs.get("durationAsFloat") or d.get("src_elapsed_time_s"))
    moving_time_s  = safe_float(attrs.get("movingDurationAsFloat") or d.get("src_moving_time_s"))
    a["duration"]        = round(duration_s)
    a["active_time"]     = round(moving_time_s) if moving_time_s else round(duration_s)
    a["duration_hms"]    = secs_to_hms(duration_s)
    a["active_time_hms"] = secs_to_hms(moving_time_s or duration_s)

    # ── elevation ─────────────────────────────────────────────────────────
    # totalClimb in attributes is in feet (Ascent's display unit)
    climb_ft = safe_float(attrs.get("totalClimb")) or safe_float(d.get("src_total_climb"))
    descent_ft = safe_float(attrs.get("totalDescent"))
    a["total_climb_ft"]   = round(climb_ft)
    a["total_descent_ft"] = round(descent_ft)
    a["total_climb_m"]    = round(climb_ft / 3.28084)

    # ── speed ─────────────────────────────────────────────────────────────
    avg_moving_spd = safe_float(attrs.get("avgMovingSpeed") or attrs.get("avgSpeed") or d.get("src_max_speed"))
    a["avg_speed_mph"]   = round(avg_moving_spd, 1)
    a["avg_pace"]        = pace_str(avg_moving_spd)
    a["max_speed_mph"]   = round(safe_float(attrs.get("maxSpeed")), 1)
    # Overall avg speed = distance / elapsed time (includes stops)
    _dur = duration_s or a.get("duration") or 0
    if dist_mi and _dur and _dur > 0:
        a["avg_overall_speed_mph"] = round(dist_mi / (_dur / 3600.0), 1)
    else:
        a["avg_overall_speed_mph"] = 0

    # ── heart rate ────────────────────────────────────────────────────────
    a["avg_heartrate"] = round(safe_float(attrs.get("avgHeartRate") or d.get("src_avg_heartrate")))
    a["max_heartrate"] = round(safe_float(attrs.get("maxHeartRate") or d.get("src_max_heartrate")))

    # ── cadence / power ───────────────────────────────────────────────────
    a["avg_cadence"] = round(safe_float(attrs.get("avgCadence") or d.get("src_avg_cadence")))
    a["max_cadence"] = round(safe_float(attrs.get("maxCadence")))
    a["avg_power"]   = round(safe_float(attrs.get("avgPower") or d.get("src_avg_power")))
    a["max_power"]   = round(safe_float(attrs.get("maxPower") or d.get("src_max_power")))
    a["work_kj"]     = round(safe_float(attrs.get("work") or d.get("src_kilojoules")))

    # ── misc ──────────────────────────────────────────────────────────────
    a["calories"]            = round(safe_float(attrs.get("calories")))
    a["suffer_score"]        = round(safe_float(attrs.get("sufferScore")))
    a["perceived_exertion"]  = d.get("perceived_exertion")

    # Photos — pass through raw JSON string; API layer parses it
    a["local_media_items_json"] = d.get("local_media_items_json")

    # User ownership
    a["user_id"] = d.get("user_id")

    # Local edits (pending Strava push) + last-known Strava visibility
    a["local_name"]        = d.get("local_name")
    a["local_description"] = d.get("local_description")
    a["local_visibility"]  = d.get("local_visibility")
    a["local_edited_at"]   = d.get("local_edited_at")
    a["strava_visibility"] = d.get("strava_visibility")
    a["local_sport_type"]  = d.get("local_sport_type")
    a["local_gear_id"]     = d.get("local_gear_id")
    a["local_gear_name"]   = d.get("local_gear_name")
    # Effective visibility: pending local override takes precedence
    a["effective_visibility"] = d.get("local_visibility") or d.get("strava_visibility")
    # Apply local overrides for display
    if d.get("local_name"):
        a["name"] = d["local_name"]
    local_desc = d.get("local_description")
    if local_desc is not None:
        a["notes"] = local_desc
    if d.get("local_sport_type"):
        a["activity_type"] = d["local_sport_type"]
    if d.get("local_gear_id") is not None:   # NULL=not set, ""=clear, "bXXX"=set
        a["equipment"] = d.get("local_gear_name") or ""

    # ── altitude ─────────────────────────────────────────────────────────
    a["max_altitude_ft"] = round(safe_float(attrs.get("maxAltitude") or d.get("src_max_elevation")))
    a["min_altitude_ft"] = round(safe_float(attrs.get("minAltitude") or d.get("src_min_elevation")))
    a["avg_altitude_ft"] = round(safe_float(attrs.get("avgAltitude")))

    # ── temperature ───────────────────────────────────────────────────────
    a["avg_temp_f"] = round(safe_float(attrs.get("avgTemperature") or d.get("src_avg_temperature")), 1)
    a["max_temp_f"] = round(safe_float(attrs.get("maxTemperature")), 1)
    a["min_temp_f"] = round(safe_float(attrs.get("minTemperature")), 1)

    return a


# ── GPS helpers ───────────────────────────────────────────────────────────────

from app.geo import haversine_m as _haversine_m   # noqa: E402  (shared helper)

# SQL fragment to exclude sentinel/invalid GPS points in WHERE clauses
_VALID_GPS_SQL = (
    "latitude_e7 != 999.0 AND longitude_e7 != 999.0"
    " AND latitude_e7 BETWEEN -90 AND 90"
    " AND longitude_e7 BETWEEN -180 AND 180"
    " AND NOT (latitude_e7 = 0.0 AND longitude_e7 = 0.0)"
)


# ── Cross-source linking ──────────────────────────────────────────────────────
# The same ride often reaches Ascent from both Strava and Ride with GPS. Before
# inserting, each importer looks for an activity of the user's that is not yet
# linked to its own service and starts at the same moment with about the same
# distance; if one exists it is linked instead of duplicated. The two services
# measure distance a little differently, hence the relative tolerance.
LINK_START_WINDOW_S = 60
LINK_DIST_TOL_MI    = 0.1
LINK_DIST_TOL_FRAC  = 0.02


def find_link_candidate(con: sqlite3.Connection, user_id: int, start_unix: int,
                        dist_mi: float, unlinked_col: str) -> Optional[int]:
    """Return the id of the activity to link to, or None.

    unlinked_col names the importer's own id column ('strava_activity_id' or
    'rwgps_trip_id'); only rows where it is empty are candidates."""
    assert unlinked_col in ("strava_activity_id", "rwgps_trip_id")
    tol = max(LINK_DIST_TOL_MI, (dist_mi or 0) * LINK_DIST_TOL_FRAC)
    row = con.execute(
        f"""SELECT id FROM activities
            WHERE user_id = ?
              AND ({unlinked_col} IS NULL OR {unlinked_col} = '')
              AND ABS(COALESCE(creation_time_override_s, creation_time_s) - ?) <= ?
              AND ABS(COALESCE(distance_mi, 0) - ?) <= ?
            ORDER BY ABS(COALESCE(creation_time_override_s, creation_time_s) - ?)
            LIMIT 1""",
        (user_id, start_unix, LINK_START_WINDOW_S, dist_mi or 0, tol, start_unix),
    ).fetchone()
    return row[0] if row else None


# ── AscentDB ──────────────────────────────────────────────────────────────────

class AscentDB:
    """Read-only access layer for the Ascent SQLite database."""

    def __init__(self, path: str):
        self.path = path
        if not os.path.exists(path):
            from app.create_db import create_db
            create_db(path)
        self._con = sqlite3.connect(path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        self._con.execute("PRAGMA journal_mode=WAL")
        # Migration: add start_lat/start_lon, map bbox and the multi-user owner
        # column if missing. user_id is what every scoped query filters on, so a
        # pre-multiuser DB is unqueryable without it; existing rows stay NULL
        # ("unowned"), which the visibility rules already handle.
        for col in ("start_lat REAL", "start_lon REAL",
                    "map_min_lat REAL", "map_max_lat REAL",
                    "map_min_lon REAL", "map_max_lon REAL",
                    "user_id INTEGER"):
            try:
                self._con.execute(f"ALTER TABLE activities ADD COLUMN {col}")
                self._con.commit()
            except Exception:
                pass
        # Migration: local edit columns for pending Strava push + known Strava visibility
        for col in ("local_name TEXT", "local_description TEXT",
                    "local_visibility TEXT", "local_edited_at INTEGER",
                    "strava_visibility TEXT",
                    "local_sport_type TEXT", "local_gear_id TEXT", "local_gear_name TEXT",
                    "perceived_exertion INTEGER"):
            try:
                self._con.execute(f"ALTER TABLE activities ADD COLUMN {col}")
                self._con.commit()
            except Exception:
                pass
        # Migration: activity source (where it first came from) + Ride with GPS link.
        # Rows that predate `source` are labelled from what they carry: a Strava id
        # means Strava, anything else was a file upload.
        for col in ("source TEXT", "rwgps_trip_id INTEGER"):
            try:
                self._con.execute(f"ALTER TABLE activities ADD COLUMN {col}")
                self._con.commit()
            except Exception:
                pass
        self._con.execute(
            "UPDATE activities SET source = CASE "
            "WHEN strava_activity_id IS NOT NULL AND strava_activity_id != '' THEN 'strava' "
            "ELSE 'file' END WHERE source IS NULL")
        self._con.commit()
        # Lazy-create points_summary table for fast segment compare
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS points_summary (
                track_id   INTEGER NOT NULL,
                seq        INTEGER NOT NULL,
                orig_idx   INTEGER NOT NULL,
                lat        REAL    NOT NULL,
                lon        REAL    NOT NULL,
                cum_dist_m REAL    NOT NULL,
                t          REAL    NOT NULL,
                PRIMARY KEY (track_id, seq)
            )
        """)
        self._con.execute(
            "CREATE INDEX IF NOT EXISTS idx_points_summary_track ON points_summary (track_id)"
        )
        # Re-apply create_db's index list so DBs that predate an index gain it
        # too. create_db.INDEXES stays the single definition; these run after the
        # ALTERs above because the user_* indexes need those columns.
        from app.create_db import INDEXES
        for idx in INDEXES:
            try:
                self._con.execute(idx)
            except Exception:
                pass
        self._con.commit()

    def close(self):
        self._con.close()

    def reader(self) -> "AscentDB":
        """This DB on a private connection, for one slow read.

        Its queries neither wait behind nor hold up the shared connection, and
        interrupt() can abort them without touching anyone else's. Close it after.
        """
        clone = copy.copy(self)
        clone._con = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        clone._con.row_factory = sqlite3.Row
        return clone

    def interrupt(self):
        """Abort the query running on this connection (callable from any thread)."""
        self._con.interrupt()

    # ── activity list ─────────────────────────────────────────────────────

    def get_activities(
        self,
        limit: int = 50,
        offset: int = 0,
        search: str = "",
        activity_type: str = "",
        sort_by: str = "creation_time_s",
        sort_dir: str = "desc",
        year: Optional[int] = None,
        user_id: Optional[int] = None,
        include_shared: bool = False,
        user_ids: Optional[list] = None,
        activity_types: Optional[list] = None,
    ) -> list[dict]:

        where, params = self._build_where(search, activity_type, year,
                                          user_id=user_id, include_shared=include_shared,
                                          user_ids=user_ids, activity_types=activity_types)
        order = self._safe_order(sort_by, sort_dir)

        sql = f"""
            SELECT * FROM activities
            {where}
            ORDER BY {order}
            LIMIT ? OFFSET ?
        """
        params += [limit, offset]
        rows = self._con.execute(sql, params).fetchall()
        return [build_activity(r) for r in rows]

    def get_activity(self, activity_id: int) -> Optional[dict]:
        row = self._con.execute(
            "SELECT * FROM activities WHERE id = ?", (activity_id,)
        ).fetchone()
        return build_activity(row) if row else None

    def delete_activities(self, ids: list[int], user_id: Optional[int] = None) -> int:
        """Delete activities (and their points/laps via CASCADE) by id list.

        When user_id is given the delete is scoped to that user's own rows
        (plus legacy unowned ones), so ids naming another user's activity are
        silently skipped rather than deleted.
        """
        if not ids:
            return 0
        placeholders = ','.join('?' * len(ids))
        scope, scope_params = "", []
        if user_id is not None:
            scope = " AND (user_id = ? OR user_id IS NULL)"
            scope_params = [user_id]
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA foreign_keys=ON")
            cur = con.execute(
                f"DELETE FROM activities WHERE id IN ({placeholders}){scope}",
                list(ids) + scope_params
            )
            count = cur.rowcount
            con.commit()
            return count
        except Exception as e:
            con.rollback()
            raise e
        finally:
            con.close()

    def block_strava_activities(self, user_id: int, strava_ids: list) -> None:
        """Record Strava activity IDs so they are never re-imported after deletion."""
        if not strava_ids:
            return
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("""
                CREATE TABLE IF NOT EXISTS strava_deleted_activities (
                    user_id            INTEGER NOT NULL,
                    strava_activity_id INTEGER NOT NULL,
                    deleted_at         INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    PRIMARY KEY (user_id, strava_activity_id)
                )
            """)
            con.executemany(
                "INSERT OR IGNORE INTO strava_deleted_activities (user_id, strava_activity_id) VALUES (?, ?)",
                [(user_id, sid) for sid in strava_ids],
            )
            con.commit()
        finally:
            con.close()

    def block_rwgps_trips(self, user_id: int, trip_ids: list) -> None:
        """Record Ride with GPS trip IDs so they are never re-imported after deletion."""
        if not trip_ids:
            return
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("""
                CREATE TABLE IF NOT EXISTS rwgps_deleted_trips (
                    user_id       INTEGER NOT NULL,
                    rwgps_trip_id INTEGER NOT NULL,
                    deleted_at    INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                    PRIMARY KEY (user_id, rwgps_trip_id)
                )
            """)
            con.executemany(
                "INSERT OR IGNORE INTO rwgps_deleted_trips (user_id, rwgps_trip_id) VALUES (?, ?)",
                [(user_id, tid) for tid in trip_ids],
            )
            con.commit()
        finally:
            con.close()

    def adopt_orphan_activities(self, user_id: int, strava_ids: list) -> int:
        """Give ownerless rows an owner. Returns how many were adopted.

        Scoped to user_id IS NULL so it can only ever claim rows that belong to
        nobody — never move an activity between two real users. Ids already
        owned by this user are skipped, so re-running is harmless.
        """
        if not strava_ids:
            return 0
        placeholders = ",".join("?" * len(strava_ids))
        con = sqlite3.connect(self.path, timeout=30)
        try:
            cur = con.execute(
                f"UPDATE activities SET user_id = ? "
                f"WHERE user_id IS NULL AND strava_activity_id IN ({placeholders})",
                [user_id] + list(strava_ids),
            )
            con.commit()
            return cur.rowcount
        finally:
            con.close()

    def get_strava_reconcile(self, user_id: int, year: int) -> dict:
        """Everything needed to reconcile one year against Strava.

        mine      — the user's own activities in that local year
        elsewhere — Strava ids present in the DB but under a different user_id
                    (None means an orphaned row, invisible to every per-user query)
        blocked   — Strava ids this user deleted; the importer skips them forever
        """
        ldt = self._local_dt()
        mine = self._con.execute(f"""
            SELECT id, strava_activity_id,
                   COALESCE(local_name, name, '(unnamed)') AS name,
                   distance_mi, date({ldt}) AS day
            FROM activities
            WHERE user_id = ? AND strftime('%Y', {ldt}) = ?
            ORDER BY {ldt}
        """, (user_id, str(year))).fetchall()

        others = self._con.execute(
            "SELECT strava_activity_id, user_id, "
            "       COALESCE(local_name, name, '(unnamed)') AS name, distance_mi "
            "FROM activities "
            "WHERE strava_activity_id IS NOT NULL AND strava_activity_id != '' "
            "  AND (user_id IS NULL OR user_id != ?)",
            (user_id,)
        ).fetchall()

        blocked = set()
        try:
            blocked = {str(r[0]) for r in self._con.execute(
                "SELECT strava_activity_id FROM strava_deleted_activities WHERE user_id = ?",
                (user_id,)
            )}
        except Exception:
            pass   # table is created lazily; absent means nothing blocked

        return {
            "mine": [
                {"id": r["id"],
                 "strava_id": str(r["strava_activity_id"]) if r["strava_activity_id"] else "",
                 "name": r["name"],
                 "distance_mi": r["distance_mi"] or 0,
                 "day": r["day"]}
                for r in mine
            ],
            "elsewhere": {
                str(r["strava_activity_id"]): {"user_id": r["user_id"], "name": r["name"]}
                for r in others
            },
            "blocked": blocked,
        }

    def count_activities(
        self, search: str = "", activity_type: str = "", year: Optional[int] = None,
        user_id: Optional[int] = None, include_shared: bool = False,
        user_ids: Optional[list] = None,
    ) -> int:
        where, params = self._build_where(search, activity_type, year,
                                          user_id=user_id, include_shared=include_shared,
                                          user_ids=user_ids)
        return self._con.execute(
            f"SELECT COUNT(*) FROM activities {where}", params
        ).fetchone()[0]

    def get_activity_types(self, user_id: Optional[int] = None,
                            include_shared: bool = False,
                            user_ids: Optional[list] = None) -> list[str]:
        """Return sorted unique activity types across all matching activities."""
        try:
            where, params = self._build_where("", "", None,
                                               user_id=user_id, include_shared=include_shared,
                                               user_ids=user_ids)
            rows = self._con.execute(
                f"SELECT attributes_json, local_sport_type FROM activities {where}",
                params
            ).fetchall()
            types: set[str] = set()
            for attrs_json, local_sport_type in rows:
                t = local_sport_type or (parse_attrs(attrs_json).get("activity") if attrs_json else None)
                if t:
                    types.add(t)
            return sorted(types)
        except Exception:
            return []

    def get_years(self, user_id: Optional[int] = None,
                  include_shared: bool = False,
                  user_ids: Optional[list] = None) -> list[int]:
        where, params = self._build_where("", "", None,
                                          user_id=user_id, include_shared=include_shared,
                                          user_ids=user_ids)
        rows = self._con.execute(
            f"""SELECT DISTINCT strftime('%Y',
                   {self._local_dt("COALESCE(creation_time_override_s, creation_time_s)")}
               ) AS y
               FROM activities
               {where}
               {"AND" if where else "WHERE"} creation_time_s IS NOT NULL
               ORDER BY y DESC""",
            params
        ).fetchall()
        return [int(r[0]) for r in rows if r[0]]

    # ── track points ──────────────────────────────────────────────────────

    def get_track_points(self, activity_id: int) -> list[dict]:
        rows = self._con.execute(
            """SELECT wall_clock_delta_s, active_time_delta_s,
                      latitude_e7, longitude_e7,
                      orig_altitude_cm, heartrate_bpm,
                      cadence_rpm, temperature_c10,
                      speed_mps, power_w, orig_distance_m, flags
               FROM points
               WHERE track_id = ?
               ORDER BY wall_clock_delta_s ASC, active_time_delta_s ASC""",
            (activity_id,),
        ).fetchall()

        result = []
        for r in rows:
            alt_ft = (r["orig_altitude_cm"] or 0) * CM_TO_FT
            result.append({
                "t":         r["wall_clock_delta_s"],
                "at":        r["active_time_delta_s"],
                "lat":       r["latitude_e7"],
                "lon":       r["longitude_e7"],
                "alt_ft":    round(alt_ft, 1),
                "alt_m":     round((r["orig_altitude_cm"] or 0) / 3.28084, 1),  # ft→m for GeoJSON (orig_altitude_cm stores feet)
                "hr":        r["heartrate_bpm"] or 0,
                "cad":       r["cadence_rpm"] or 0,
                "temp_f":    round(f10_to_f(r["temperature_c10"]) or 0, 1),
                "speed_mph": round(mps_to_mph(r["speed_mps"] or 0), 2),
                "power":     r["power_w"] or 0,
                "dist_m":    r["orig_distance_m"] or 0,  # miles (orig_distance_m column stores miles)
                "flags":     r["flags"] or 0,
            })
        return result

    def get_track_points_geojson(self, activity_id: int) -> dict:
        pts = self.get_track_points(activity_id)
        # Filter bad GPS points (0,0 or out of range)
        # BAD_LATLON = 999.0 (from Defs.h) marks dead zone points — exclude those
        # Also exclude 0,0 (null island) and anything outside valid ranges
        coords = [
            [p["lon"], p["lat"], p["alt_m"]]
            for p in pts
            if p["lat"] != 999.0 and p["lon"] != 999.0
            and -90.0 <= p["lat"] <= 90.0
            and -180.0 <= p["lon"] <= 180.0
            and not (p["lat"] == 0.0 and p["lon"] == 0.0)
        ]
        return {
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": coords},
            "properties": {"activity_id": activity_id},
        }

    # points_rows tuple positions, for the channel-loss guard below.
    _POINT_CHANNELS = {"heartrate_bpm": 6, "cadence_rpm": 7,
                       "temperature_c10": 8, "power_w": 10}

    def _would_lose_channels(self, con, activity_id: int, points_rows: list) -> list:
        """Channels that are stored today but absent from every incoming row.

        Guards against a caller re-storing a stream it fetched with an incomplete
        set of Strava keys: because store_points() marks points_saved=1, such a
        write is permanent and silent. This is exactly how power, cadence and
        temperature were once wiped from hundreds of activities.
        """
        try:
            existing = con.execute(
                "SELECT " + ", ".join(
                    f"SUM(CASE WHEN {col} > 0 THEN 1 ELSE 0 END)"
                    for col in self._POINT_CHANNELS
                ) + " FROM points WHERE track_id=?", (activity_id,)
            ).fetchone()
        except Exception:
            return []
        if not existing or not any(existing):
            return []                      # nothing stored yet — nothing to lose

        lost = []
        for (col, idx), had in zip(self._POINT_CHANNELS.items(), existing):
            if not had:
                continue
            incoming = any((r[idx] or 0) > 0 for r in points_rows)
            if not incoming:
                lost.append(col)
        return lost

    def store_points(self, activity_id: int, points_rows: list, force: bool = False) -> int:
        """
        Insert GPS points into the points table and update points_saved/points_count.
        points_rows: list of tuples matching points table columns (without id).
        Returns number of rows inserted.

        Refuses to replace a richer stream with a poorer one — if the stored
        points carry a channel (power, cadence, HR, temperature) that every
        incoming row lacks, the write is skipped and 0 returned. Pass force=True
        to overwrite anyway (e.g. a deliberate re-import).
        """
        if not points_rows:
            return 0
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA foreign_keys=ON")
            if not force:
                lost = self._would_lose_channels(con, activity_id, points_rows)
                if lost:
                    import logging
                    logging.getLogger("uvicorn").warning(
                        "store_points(%s): refusing to overwrite — incoming stream is "
                        "missing %s that the stored stream has. The caller likely "
                        "requested an incomplete Strava key set; use "
                        "strava_importer.STRAVA_STREAM_KEYS.",
                        activity_id, ", ".join(lost),
                    )
                    return 0
            # Delete any existing points for this activity first
            con.execute("DELETE FROM points WHERE track_id=?", (activity_id,))
            con.executemany("""
                INSERT INTO points (
                    track_id, wall_clock_delta_s, active_time_delta_s,
                    latitude_e7, longitude_e7, orig_altitude_cm,
                    heartrate_bpm, cadence_rpm, temperature_c10,
                    speed_mps, power_w, orig_distance_m, flags
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, points_rows)
            count = len(points_rows)
            con.execute(
                "UPDATE activities SET points_saved=1, points_count=? WHERE id=?",
                (count, activity_id)
            )
            con.commit()
        except Exception as e:
            con.rollback()
            raise e
        finally:
            con.close()
        self.build_points_summary(activity_id)
        return count

    def build_points_summary(self, activity_id: int, n_samples: int = 300) -> int:
        """
        Compute and store a subsampled (lat, lon, cum_dist_m, t) summary for an activity.
        Used by segment_compare to avoid loading full point dicts for non-matching candidates.
        Opens its own connection so it is safe to call from any thread.
        Returns number of rows inserted.
        """
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            rows = con.execute(
                f"""SELECT latitude_e7, longitude_e7, wall_clock_delta_s
                   FROM points
                   WHERE track_id = ?
                     AND {_VALID_GPS_SQL}
                   ORDER BY wall_clock_delta_s ASC, active_time_delta_s ASC""",
                (activity_id,)
            ).fetchall()

            if len(rows) < 2:
                return 0

            cum = [0.0]
            for i in range(1, len(rows)):
                cum.append(cum[-1] + _haversine_m(rows[i-1][0], rows[i-1][1], rows[i][0], rows[i][1]))

            # Subsample evenly; always include last point
            step = max(1, len(rows) // n_samples)
            indices = list(range(0, len(rows), step))
            if indices[-1] != len(rows) - 1:
                indices.append(len(rows) - 1)

            summary_rows = [
                (activity_id, seq, orig_idx,
                 rows[orig_idx][0], rows[orig_idx][1],
                 cum[orig_idx], rows[orig_idx][2])
                for seq, orig_idx in enumerate(indices)
            ]

            con.execute("DELETE FROM points_summary WHERE track_id=?", (activity_id,))
            con.executemany(
                """INSERT INTO points_summary
                   (track_id, seq, orig_idx, lat, lon, cum_dist_m, t)
                   VALUES (?,?,?,?,?,?,?)""",
                summary_rows
            )
            con.commit()
            return len(summary_rows)
        except Exception as e:
            con.rollback()
            raise e
        finally:
            con.close()

    def get_points_summary(self, activity_id: int) -> list[dict]:
        """Return the precomputed subsampled track for segment compare matching."""
        rows = self._con.execute(
            """SELECT seq, orig_idx, lat, lon, cum_dist_m, t
               FROM points_summary WHERE track_id = ?
               ORDER BY seq ASC""",
            (activity_id,)
        ).fetchall()
        return [
            {"seq": r[0], "orig_idx": r[1], "lat": r[2], "lon": r[3],
             "cum_dist_m": r[4], "t": r[5]}
            for r in rows
        ]

    def backfill_points_summary(self, n_samples: int = 300) -> dict:
        """
        Build points_summary for all activities that have points but no summary yet.
        Uses a single dedicated connection for the whole operation — safe to run in a
        background thread without touching self._con.
        Returns {"processed": N, "skipped": M}.
        """
        con = sqlite3.connect(self.path, timeout=60)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")

        try:
            activities = con.execute(
                """SELECT a.id FROM activities a
                   WHERE a.points_saved = 1 AND a.points_count > 0
                     AND NOT EXISTS (
                         SELECT 1 FROM points_summary ps WHERE ps.track_id = a.id
                     )"""
            ).fetchall()
        except Exception:
            con.close()
            return {"processed": 0, "skipped": 0}

        processed = 0
        skipped = 0
        batch: list = []
        BATCH_SIZE = 50

        for row in activities:
            act_id = row[0]
            try:
                pts = con.execute(
                    f"""SELECT latitude_e7, longitude_e7, wall_clock_delta_s
                       FROM points
                       WHERE track_id = ?
                         AND {_VALID_GPS_SQL}
                       ORDER BY wall_clock_delta_s ASC, active_time_delta_s ASC""",
                    (act_id,)
                ).fetchall()

                if len(pts) < 2:
                    skipped += 1
                    continue

                cum = [0.0]
                for i in range(1, len(pts)):
                    cum.append(cum[-1] + _haversine_m(pts[i-1][0], pts[i-1][1], pts[i][0], pts[i][1]))

                step = max(1, len(pts) // n_samples)
                indices = list(range(0, len(pts), step))
                if indices[-1] != len(pts) - 1:
                    indices.append(len(pts) - 1)

                for seq, orig_idx in enumerate(indices):
                    batch.append((act_id, seq, orig_idx,
                                  pts[orig_idx][0], pts[orig_idx][1],
                                  cum[orig_idx], pts[orig_idx][2]))
                processed += 1

                if len(batch) >= BATCH_SIZE * n_samples:
                    con.executemany(
                        """INSERT OR REPLACE INTO points_summary
                           (track_id, seq, orig_idx, lat, lon, cum_dist_m, t)
                           VALUES (?,?,?,?,?,?,?)""",
                        batch
                    )
                    con.commit()
                    batch.clear()

            except Exception:
                skipped += 1

        if batch:
            try:
                con.executemany(
                    """INSERT OR REPLACE INTO points_summary
                       (track_id, seq, orig_idx, lat, lon, cum_dist_m, t)
                       VALUES (?,?,?,?,?,?,?)""",
                    batch
                )
                con.commit()
            except Exception:
                pass

        con.close()
        return {"processed": processed, "skipped": skipped}

    def get_chart_data_for_points(self, activity_id: int) -> dict:
        all_pts = self.get_track_points(activity_id)
        # Exclude BAD_LATLON (999.0) dead zone markers from chart data
        # Also exclude points where distance is BAD_DISTANCE (1000000m) 
        BAD_DIST_VAL = 1000.0 * 1000.0
        # BAD_LATLON=999.0, BAD_ALTITUDE=1000*1000, BAD_DISTANCE=1000*1000
        BAD_VAL = 999999.0
        pts = [p for p in all_pts
               if p["lat"] != 999.0 and p["lon"] != 999.0
               and p["alt_ft"] < BAD_VAL]

        # BAD_DISTANCE = 1000000.0 (1000*1000) marks points without valid distance
        # Filter these out and check if any real distance data exists
        BAD_DISTANCE = 999999.0  # BAD_DISTANCE = 1000*1000
        dist_m_raw = [p["dist_m"] for p in pts]  # miles (orig_distance_m stores miles)
        clean_dist = [v for v in dist_m_raw if 0 < v < BAD_DISTANCE]
        has_dist = len(clean_dist) > len(pts) * 0.5  # >50% valid points have distance

        if has_dist:
            # Stored in miles — convert to metres for chart (JS divides by 1609)
            dist_m = []
            last_good = 0.0
            for v in dist_m_raw:
                if v >= BAD_DISTANCE:
                    dist_m.append(last_good * 1609.344)
                else:
                    dist_m.append(v * 1609.344)  # miles → metres
                    last_good = v
        else:
            # Calculate cumulative distance from GPS coordinates (haversine) in metres
            dist_m = [0.0]
            for i in range(1, len(pts)):
                dist_m.append(dist_m[-1] + _haversine_m(pts[i-1]["lat"], pts[i-1]["lon"], pts[i]["lat"], pts[i]["lon"]))

        return {
            "time":    [p["t"] for p in pts],   # wall_clock_delta_s = cumulative elapsed seconds
            "alt_ft":  [p["alt_ft"] for p in pts],
            "hr":      [p["hr"] for p in pts],
            "speed":   [p["speed_mph"] for p in pts],
            "power":   [p["power"] for p in pts],
            "cadence": [p["cad"] for p in pts],
            "temp_f":  [p["temp_f"] for p in pts],
            "dist_m":  dist_m,  # in miles (orig_distance_m stores miles)
        }

    # ── laps ──────────────────────────────────────────────────────────────

    def get_laps(self, activity_id: int) -> list[dict]:
        try:
            rows = self._con.execute(
                "SELECT * FROM laps WHERE track_id = ? ORDER BY lap_index ASC",
                (activity_id,),
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            return []

    # ── dashboard stats ───────────────────────────────────────────────────

    def get_dashboard_stats(self, user_id: Optional[int] = None,
                             include_shared: bool = False) -> dict:
        # Aggregate from activities table + attributes_json
        where, params = self._build_where("", "", None,
                                          user_id=user_id, include_shared=include_shared)
        row = self._con.execute(
            f"""SELECT
                COUNT(*)                                                AS total,
                SUM(distance_mi)                                        AS total_dist,
                SUM(src_moving_time_s)                                  AS total_moving_s,
                SUM(src_total_climb)                                    AS total_climb_ft,
                AVG(src_avg_heartrate)                                  AS avg_hr,
                MAX(distance_mi)                                        AS longest_mi,
                MAX(src_total_climb)                                    AS most_climb_ft
               FROM activities {where}""",
            params
        ).fetchone()

        climb_where = (where + " AND " if where else " WHERE ")
        climb_row = self._con.execute(
            f"""SELECT SUM(CAST(json_extract(attributes_json,'$.totalClimb') AS REAL)) AS c
               FROM activities
               {climb_where}src_total_climb IS NULL OR src_total_climb = 0""",
            params
        ).fetchone()

        total_climb = (row["total_climb_ft"] or 0) + (climb_row["c"] or 0)

        # Earliest activity, on the athlete's local calendar day (as the charts bucket).
        first_where = (where + " AND " if where else " WHERE ")
        first_row = self._con.execute(
            f"SELECT MIN(date({self._local_dt()})) AS d FROM activities "
            f"{first_where}creation_time_s IS NOT NULL",
            params
        ).fetchone()
        from datetime import date
        first_date = (date.fromisoformat(first_row["d"])
                      if first_row and first_row["d"] else None)

        return {
            "first_activity_date": first_date,
            "total_activities":  row["total"] or 0,
            "total_distance_mi": round(row["total_dist"] or 0, 1),
            "total_distance_km": round((row["total_dist"] or 0) * 1.60934, 1),
            "total_active_hms":  secs_to_hms(row["total_moving_s"] or 0),
            "total_climb_ft":    round(total_climb),
            "total_climb_m":     round(total_climb / 3.28084),
            "avg_heartrate":     round(row["avg_hr"] or 0),
            "longest_mi":        round(row["longest_mi"] or 0, 2),
            "most_climb_ft":     round(row["most_climb_ft"] or 0),
        }

    def get_monthly_totals(self, year: Optional[int] = None,
                           user_id: Optional[int] = None,
                           include_shared: bool = False,
                           activity_types: Optional[list] = None) -> list[dict]:
        base_where, params = self._build_where("", "", year,
                                                user_id=user_id, include_shared=include_shared,
                                                activity_types=activity_types)
        where = base_where if base_where else "WHERE creation_time_s IS NOT NULL"
        if base_where:
            where += " AND creation_time_s IS NOT NULL"

        ldt = self._local_dt()
        rows = self._con.execute(
            f"""SELECT
                    strftime('%Y-%m', {ldt}) AS month,
                    COUNT(*)            AS count,
                    COUNT(DISTINCT date({ldt})) AS active_days,
                    SUM(distance_mi)    AS dist_mi,
                    SUM(src_total_climb) AS climb_ft,
                    SUM(src_moving_time_s) AS moving_s,
                    MAX(src_total_climb) AS max_climb_ft,
                    AVG(CASE WHEN src_avg_power     > 0 THEN src_avg_power     END) AS avg_power_w,
                    AVG(CASE WHEN src_avg_heartrate > 0 THEN src_avg_heartrate END) AS avg_hr
                FROM activities
                {where}
                GROUP BY month
                ORDER BY month ASC""",
            params,
        ).fetchall()

        return [
            {
                "month":        r["month"],
                "count":        r["count"],
                "active_days":  r["active_days"],
                "dist_mi":      r["dist_mi"] or 0,
                "climb_ft":     r["climb_ft"] or 0,
                "active_h":     (r["moving_s"] or 0) / 3600,
                "max_climb_ft": round(r["max_climb_ft"] or 0),
                "avg_power_w":  round(r["avg_power_w"] or 0),
                "avg_hr":       round(r["avg_hr"] or 0),
            }
            for r in rows
        ]

    def get_weekly_totals(self, year: Optional[int] = None,
                          month: Optional[int] = None,
                          user_id: Optional[int] = None,
                          include_shared: bool = False,
                          activity_types: Optional[list] = None) -> list[dict]:
        base_where, params = self._build_where("", "", year,
                                                user_id=user_id, include_shared=include_shared,
                                                activity_types=activity_types)
        where = base_where if base_where else "WHERE creation_time_s IS NOT NULL"
        if base_where:
            where += " AND creation_time_s IS NOT NULL"
        # Bucket by the activity's own local time, not UTC — a Sunday-evening ride
        # in UTC-8 is already Monday in UTC and would land in the wrong week.
        local_dt = self._local_dt()

        if month:
            # Filter by the activity's actual date falling in the month.
            # Weeks that straddle the month boundary will still appear, showing
            # only the days that fall within the selected month.
            where += (
                f" AND strftime('%m', date({local_dt}))"
                f" = '{month:02d}'"
            )

        # Use the Monday of each week as the group key (reliable cross-year grouping)
        # SQLite: 'weekday 1' = Monday; subtract days to get Monday of that week
        rows = self._con.execute(
            f"""SELECT
                    date({local_dt}, '-' || ((strftime('%w', {local_dt}) + 6) % 7) || ' days') AS week,
                    COUNT(*)               AS count,
                    COUNT(DISTINCT date({local_dt})) AS active_days,
                    SUM(distance_mi)       AS dist_mi,
                    SUM(src_total_climb)   AS climb_ft,
                    SUM(src_moving_time_s) AS moving_s,
                    MAX(src_total_climb)   AS max_climb_ft,
                    AVG(CASE WHEN src_avg_power     > 0 THEN src_avg_power     END) AS avg_power_w,
                    AVG(CASE WHEN src_avg_heartrate > 0 THEN src_avg_heartrate END) AS avg_hr
                FROM activities
                {where}
                GROUP BY week
                ORDER BY week ASC""",
            params,
        ).fetchall()

        return [
            {
                "week":         r["week"],
                "count":        r["count"],
                "active_days":  r["active_days"],
                "dist_mi":      r["dist_mi"] or 0,
                "climb_ft":     r["climb_ft"] or 0,
                "active_h":     (r["moving_s"] or 0) / 3600,
                "max_climb_ft": round(r["max_climb_ft"] or 0),
                "avg_power_w":  round(r["avg_power_w"] or 0),
                "avg_hr":       round(r["avg_hr"] or 0),
            }
            for r in rows
        ]

    def _daily_totals_raw(self, user_id: int, d_start: str, d_end: str,
                          activity_types: Optional[list] = None) -> dict:
        type_frag, type_params = self._type_filter_sql(activity_types)
        ldt = self._local_dt()
        rows = self._con.execute(f"""
            SELECT
                date({ldt}) AS day,
                COUNT(*)               AS count,
                SUM(distance_mi)       AS dist_mi,
                SUM(src_total_climb)   AS climb_ft,
                SUM(src_moving_time_s) AS moving_s,
                MAX(src_total_climb)   AS max_climb_ft,
                AVG(CASE WHEN src_avg_power     > 0 THEN src_avg_power     END) AS avg_power_w,
                AVG(CASE WHEN src_avg_heartrate > 0 THEN src_avg_heartrate END) AS avg_hr
            FROM activities
            WHERE user_id = ?
              AND date({ldt}) BETWEEN ? AND ?
              {"AND " + type_frag if type_frag else ""}
            GROUP BY day
            ORDER BY day ASC
        """, [user_id, d_start, d_end] + type_params).fetchall()
        return {r["day"]: r for r in rows}

    @staticmethod
    def _day_entry(day: str, r) -> dict:
        return {
            "day":          day,
            "count":        r["count"] if r else 0,
            "active_days":  1 if r else 0,
            "dist_mi":      (r["dist_mi"]  or 0) if r else 0,
            "climb_ft":     (r["climb_ft"] or 0) if r else 0,
            "active_h":     ((r["moving_s"] or 0) if r else 0) / 3600,
            "max_climb_ft": round((r["max_climb_ft"] or 0) if r else 0),
            "avg_power_w":  round((r["avg_power_w"]  or 0) if r else 0),
            "avg_hr":       round((r["avg_hr"]       or 0) if r else 0),
        }

    def get_daily_totals(self, user_id: int, week_start: str,
                         activity_types: Optional[list] = None) -> list[dict]:
        """Return daily activity totals for the 7-day week starting on week_start (YYYY-MM-DD)."""
        from datetime import date, timedelta
        d0 = date.fromisoformat(week_start)
        week_end = (d0 + timedelta(days=6)).isoformat()
        day_map = self._daily_totals_raw(user_id, week_start, week_end, activity_types)
        return [self._day_entry((d0 + timedelta(days=i)).isoformat(),
                                day_map.get((d0 + timedelta(days=i)).isoformat()))
                for i in range(7)]

    def get_daily_totals_for_month(self, user_id: int, year: int, month: int,
                                   activity_types: Optional[list] = None) -> list[dict]:
        """Return daily activity totals for every day in the given month."""
        import calendar
        from datetime import date, timedelta
        d0 = date(year, month, 1)
        days_in_month = calendar.monthrange(year, month)[1]
        d_end = date(year, month, days_in_month)
        day_map = self._daily_totals_raw(user_id, d0.isoformat(), d_end.isoformat(),
                                         activity_types)
        return [self._day_entry((d0 + timedelta(days=i)).isoformat(),
                                day_map.get((d0 + timedelta(days=i)).isoformat()))
                for i in range(days_in_month)]

    def get_range_totals(self, user_id: int, start: str, end: str,
                         activity_types: Optional[list] = None) -> dict:
        """Totals for an inclusive custom date range, bucketed to suit its span.

        A fortnight wants day bars and a decade wants year bars, so the bucket
        is chosen here and named in the result; the caller labels the axis from
        `granularity` rather than guessing. Day buckets are gap-filled so an
        idle day is a zero rather than a missing bar, matching the week view.
        """
        from datetime import date, timedelta
        d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
        if d1 < d0:
            d0, d1 = d1, d0
        span = (d1 - d0).days + 1

        ldt = self._local_dt()
        if span <= 62:
            gran, key_sql = "day", f"date({ldt})"
        elif span <= 760:
            gran, key_sql = "month", f"strftime('%Y-%m', {ldt})"
        else:
            gran, key_sql = "year", f"strftime('%Y', {ldt})"

        where  = f"WHERE user_id = ? AND date({ldt}) BETWEEN ? AND ?"
        params = [user_id, d0.isoformat(), d1.isoformat()]
        type_frag, type_params = self._type_filter_sql(activity_types)
        if type_frag:
            where += " AND " + type_frag
            params += type_params

        rows = self._con.execute(f"""
            SELECT {key_sql}             AS bucket,
                   COUNT(*)              AS count,
                   COUNT(DISTINCT date({ldt})) AS active_days,
                   SUM(distance_mi)      AS dist_mi,
                   SUM(src_total_climb)  AS climb_ft,
                   SUM(src_moving_time_s) AS moving_s,
                   MAX(src_total_climb)  AS max_climb_ft,
                   AVG(CASE WHEN src_avg_power     > 0 THEN src_avg_power     END) AS avg_power_w,
                   AVG(CASE WHEN src_avg_heartrate > 0 THEN src_avg_heartrate END) AS avg_hr
            FROM activities
            {where}
            GROUP BY bucket
            ORDER BY bucket ASC
        """, params).fetchall()

        def entry(bucket, r):
            return {
                gran:           bucket,
                "count":        r["count"] if r else 0,
                "active_days":  (1 if r else 0) if gran == "day" else (r["active_days"] if r else 0),
                "dist_mi":      (r["dist_mi"]  or 0) if r else 0,
                "climb_ft":     (r["climb_ft"] or 0) if r else 0,
                "active_h":     ((r["moving_s"] or 0) if r else 0) / 3600,
                "max_climb_ft": round((r["max_climb_ft"] or 0) if r else 0),
                "avg_power_w":  round((r["avg_power_w"]  or 0) if r else 0),
                "avg_hr":       round((r["avg_hr"]       or 0) if r else 0),
            }

        if gran == "day":
            found = {r["bucket"]: r for r in rows}
            out = [entry(d, found.get(d)) for d in
                   ((d0 + timedelta(days=i)).isoformat() for i in range(span))]
        else:
            out = [entry(r["bucket"], r) for r in rows]

        return {"granularity": gran, "rows": out}

    def get_activities_missing_points(self, user_id: int,
                                       year: Optional[int] = None,
                                       month: Optional[int] = None,
                                       week_start: Optional[str] = None,
                                       activity_types: Optional[list] = None,
                                       start: Optional[str] = None,
                                       end: Optional[str] = None) -> dict:
        """Return IDs of activities that have no local points but have a Strava ID to fetch from."""
        where_parts = [
            "user_id = ?",
            "points_saved = 0",
            "strava_activity_id IS NOT NULL",
            "strava_activity_id != ''",
        ]
        params: list = [user_id]
        ldt = self._local_dt()
        if start and end:
            # A custom range replaces the year/month/week selectors entirely.
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([start, end])
            year = month = week_start = None
        if year:
            where_parts.append(f"strftime('%Y', {ldt}) = ?")
            params.append(str(year))
        if month:
            where_parts.append(f"strftime('%m', {ldt}) = '{month:02d}'")
        if week_start:
            from datetime import date, timedelta
            week_end = (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([week_start, week_end])
        type_frag, type_params = self._type_filter_sql(activity_types)
        if type_frag:
            where_parts.append(type_frag)
            params.extend(type_params)
        where = "WHERE " + " AND ".join(where_parts)
        rows = self._con.execute(
            f"SELECT id FROM activities {where} ORDER BY creation_time_s DESC", params
        ).fetchall()
        ids = [r["id"] for r in rows]
        return {"total": len(ids), "activity_ids": ids}

    def get_zone_time(self, user_id: int, year: Optional[int] = None, month: Optional[int] = None,
                      week_start: Optional[str] = None,
                      activity_types: Optional[list] = None,
                      start: Optional[str] = None,
                      end: Optional[str] = None) -> dict:
        """Return time (minutes) spent in each HR and power zone for the given filter.

        HR zones use % of max_hr (Garmin 5-zone model).
        Power zones use % of FTP (6-zone model).
        Returns zeros if max_hr / ftp not configured.
        """
        profile = self.get_user_profile(user_id)
        max_hr = profile.get("max_hr")
        ftp    = profile.get("ftp_watts")

        where_parts = [
            "a.user_id = ?",
            "p.active_time_delta_s > 0",
            "p.active_time_delta_s < 60",   # exclude gaps/pauses
        ]
        params: list = [user_id]
        ldt = self._local_dt("a.creation_time_s", "a.seconds_from_gmt_at_sync")
        if start and end:
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([start, end])
            year = month = week_start = None
        if year:
            where_parts.append(f"strftime('%Y', {ldt}) = ?")
            params.append(str(year))
        if month:
            where_parts.append(f"strftime('%m', {ldt}) = '{month:02d}'")
        if week_start:
            from datetime import date, timedelta
            week_end = (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([week_start, week_end])
        type_frag, type_params = self._type_filter_sql(activity_types, alias="a")
        if type_frag:
            where_parts.append(type_frag)
            params.extend(type_params)
        where = "WHERE " + " AND ".join(where_parts)

        hr_result = [0.0] * 5
        pw_result = [0.0] * 6

        if max_hr:
            b = [0.60 * max_hr, 0.70 * max_hr, 0.80 * max_hr, 0.90 * max_hr]
            row = self._con.execute(f"""
                SELECT
                  SUM(CASE WHEN p.heartrate_bpm > 0 AND p.heartrate_bpm < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.heartrate_bpm >= ? AND p.heartrate_bpm < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.heartrate_bpm >= ? AND p.heartrate_bpm < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.heartrate_bpm >= ? AND p.heartrate_bpm < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.heartrate_bpm >= ? THEN p.active_time_delta_s ELSE 0 END)
                FROM points p JOIN activities a ON p.track_id = a.id {where}
            """, [b[0],
                  b[0], b[1],
                  b[1], b[2],
                  b[2], b[3],
                  b[3]] + params).fetchone()
            if row:
                hr_result = [round((row[i] or 0) / 60, 1) for i in range(5)]

        if ftp:
            b = [0.55 * ftp, 0.75 * ftp, 0.90 * ftp, 1.05 * ftp, 1.20 * ftp]
            row = self._con.execute(f"""
                SELECT
                  SUM(CASE WHEN p.power_w > 0 AND p.power_w < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.power_w >= ? AND p.power_w < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.power_w >= ? AND p.power_w < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.power_w >= ? AND p.power_w < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.power_w >= ? AND p.power_w < ? THEN p.active_time_delta_s ELSE 0 END),
                  SUM(CASE WHEN p.power_w >= ? THEN p.active_time_delta_s ELSE 0 END)
                FROM points p JOIN activities a ON p.track_id = a.id {where}
            """, [b[0],
                  b[0], b[1],
                  b[1], b[2],
                  b[2], b[3],
                  b[3], b[4],
                  b[4]] + params).fetchone()
            if row:
                pw_result = [round((row[i] or 0) / 60, 1) for i in range(6)]

        return {
            "hr_zones_min":    hr_result,
            "power_zones_min": pw_result,
            "max_hr": max_hr,
            "ftp":    ftp,
        }

    def get_fingerprint_data(self, user_id: int, year: Optional[int] = None,
                              month: Optional[int] = None,
                              week_start: Optional[str] = None,
                              skip_zones: bool = False,
                              activity_types: Optional[list] = None,
                              start: Optional[str] = None,
                              end: Optional[str] = None) -> dict:
        """Compute Training Fingerprint scores (0–100) for the given period.

        Dimensions:
          volume      – total distance vs personal best (same period granularity)
          climbing    – climb density (ft/mi) vs personal best
          speed       – avg speed (mi/h) vs personal best
          consistency – active days / days in period  (%)
          endurance   – (Z1+Z2) / total HR-zone time  (%) — 0 if no max_hr
          intensity   – (Z4+Z5) / total HR-zone time  (%) — 0 if no max_hr
        """
        import calendar as _cal

        # ── build WHERE for current period ──────────────────────────────────
        where_parts: list = ["user_id = ?"]
        params: list = [user_id]

        ldt = self._local_dt()
        span_days = None
        if start and end:
            from datetime import date as _d
            a, b = _d.fromisoformat(start), _d.fromisoformat(end)
            if b < a:
                a, b = b, a
            span_days = (b - a).days + 1
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([start, end])
            week_start = month = year = None
        elif week_start:
            from datetime import date, timedelta
            week_end = (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([week_start, week_end])
        elif month and year:
            where_parts.append(f"strftime('%Y', {ldt}) = ?")
            where_parts.append(f"strftime('%m', {ldt}) = '{month:02d}'")
            params.append(str(year))
        elif year:
            where_parts.append(f"strftime('%Y', {ldt}) = ?")
            params.append(str(year))

        type_frag, type_params = self._type_filter_sql(activity_types)
        if type_frag:
            where_parts.append(type_frag)
            params.extend(type_params)

        where = "WHERE " + " AND ".join(where_parts)

        # ── current period totals ────────────────────────────────────────────
        row = self._con.execute(f"""
            SELECT
                SUM(distance_mi)       AS dist_mi,
                SUM(src_total_climb)   AS climb_ft,
                SUM(src_moving_time_s) AS moving_s,
                COUNT(DISTINCT date({ldt})) AS active_days
            FROM activities {where}
        """, params).fetchone()

        if not row or not (row["dist_mi"] or row["active_days"]):
            return {"has_data": False, "has_hr": False}

        cur_dist   = float(row["dist_mi"]   or 0)
        cur_climb  = float(row["climb_ft"]  or 0)
        cur_h      = float(row["moving_s"]  or 0) / 3600.0
        cur_active = int(row["active_days"] or 0)

        # ── days in period (for consistency) ────────────────────────────────
        if span_days:
            period_days = span_days
        elif week_start:
            period_days = 7
        elif month and year:
            period_days = _cal.monthrange(year, month)[1]
        elif year:
            period_days = 366 if _cal.isleap(year) else 365
        else:
            bounds = self._con.execute(
                "SELECT MIN(creation_time_s), MAX(creation_time_s) "
                "FROM activities WHERE user_id = ?", [user_id]
            ).fetchone()
            period_days = max(1, ((bounds[1] or 0) - (bounds[0] or 0)) // 86400) if bounds[0] else 365

        # ── raw dimension values ─────────────────────────────────────────────
        climb_dens  = cur_climb / cur_dist if cur_dist > 0 else 0   # ft / mi
        avg_speed   = cur_dist / cur_h     if cur_h    > 0 else 0   # mph
        consistency = min(100.0, cur_active / period_days * 100)

        # ── all-time normalization: same granularity ─────────────────────────
        if span_days:
            # No natural grain for an arbitrary range, so normalise against
            # whichever regular period is closest in length to it.
            norm_group = (f"strftime('%Y-%W', {ldt})" if span_days <= 10
                          else f"strftime('%Y-%m', {ldt})" if span_days <= 45
                          else f"strftime('%Y', {ldt})")
        elif week_start:
            norm_group = f"strftime('%Y-%W', {ldt})"
        elif month and year:
            norm_group = f"strftime('%Y-%m', {ldt})"
        else:
            norm_group = f"strftime('%Y', {ldt})"

        norm_rows = self._con.execute(f"""
            SELECT
                SUM(distance_mi)       AS dist_mi,
                SUM(src_total_climb)   AS climb_ft,
                SUM(src_moving_time_s) AS moving_s
            FROM activities
            WHERE user_id = ?
              {"AND " + type_frag if type_frag else ""}
            GROUP BY {norm_group}
            HAVING SUM(distance_mi) > 0
        """, [user_id] + type_params).fetchall()

        def pct90(vals: list) -> float:
            sv = sorted(v for v in vals if v > 0)
            if not sv:
                return 1.0
            return sv[min(len(sv) - 1, int(len(sv) * 0.90))] or 1.0

        if norm_rows:
            best_dist  = pct90([float(r["dist_mi"] or 0) for r in norm_rows])
            denss, speeds = [], []
            for r in norm_rows:
                d = float(r["dist_mi"] or 0)
                c = float(r["climb_ft"] or 0)
                h = float(r["moving_s"] or 0) / 3600.0
                if d > 0:
                    denss.append(c / d)
                if h > 0 and d > 0:
                    speeds.append(d / h)
            best_dens  = pct90(denss)  if denss  else max(climb_dens, 1.0)
            best_speed = pct90(speeds) if speeds  else max(avg_speed,  1.0)
        else:
            best_dist  = max(cur_dist, 1.0)
            best_dens  = max(climb_dens, 1.0)
            best_speed = max(avg_speed,  1.0)

        def score(val: float, best: float) -> int:
            if best <= 0:
                return 0
            return min(100, round(val / best * 100))

        # ── HR zone scores ───────────────────────────────────────────────────
        endurance_score = 0
        intensity_score = 0
        has_hr = False

        if not skip_zones:
            profile = self.get_user_profile(user_id)
            if profile.get("max_hr"):
                zone_data = self.get_zone_time(user_id, year=year, month=month, week_start=week_start,
                                               activity_types=activity_types,
                                               start=start, end=end)
                hr_zones  = zone_data.get("hr_zones_min", [0] * 5)
                total     = sum(hr_zones)
                if total > 0:
                    has_hr          = True
                    endurance_score = round((hr_zones[0] + hr_zones[1]) / total * 100)
                    intensity_score = round((hr_zones[3] + hr_zones[4]) / total * 100)

        return {
            "has_data":    True,
            "has_hr":      has_hr,
            "zones_ready": not skip_zones,
            "volume":      score(cur_dist, best_dist),
            "climbing":    score(climb_dens, best_dens),
            "speed":       score(avg_speed, best_speed),
            "consistency": round(consistency),
            "endurance":   endurance_score,
            "intensity":   intensity_score,
        }

    def get_yearly_totals(self, year: Optional[int] = None,
                          user_id: Optional[int] = None,
                          include_shared: bool = False,
                          activity_types: Optional[list] = None) -> list[dict]:
        base_where, params = self._build_where("", "", year,
                                                user_id=user_id, include_shared=include_shared,
                                                activity_types=activity_types)
        where = base_where if base_where else "WHERE creation_time_s IS NOT NULL"
        if base_where:
            where += " AND creation_time_s IS NOT NULL"

        ldt = self._local_dt()
        rows = self._con.execute(
            f"""SELECT
                    strftime('%Y', {ldt}) AS year,
                    COUNT(*)               AS count,
                    COUNT(DISTINCT date({ldt})) AS active_days,
                    SUM(distance_mi)       AS dist_mi,
                    SUM(src_total_climb)   AS climb_ft,
                    SUM(src_moving_time_s) AS moving_s,
                    MAX(src_total_climb)   AS max_climb_ft,
                    AVG(CASE WHEN src_avg_power     > 0 THEN src_avg_power     END) AS avg_power_w,
                    AVG(CASE WHEN src_avg_heartrate > 0 THEN src_avg_heartrate END) AS avg_hr
                FROM activities
                {where}
                GROUP BY year
                ORDER BY year ASC""",
            params,
        ).fetchall()

        return [
            {
                "year":         r["year"],
                "count":        r["count"],
                "active_days":  r["active_days"],
                "dist_mi":      r["dist_mi"] or 0,
                "climb_ft":     r["climb_ft"] or 0,
                "active_h":     (r["moving_s"] or 0) / 3600,
                "max_climb_ft": round(r["max_climb_ft"] or 0),
                "avg_power_w":  round(r["avg_power_w"] or 0),
                "avg_hr":       round(r["avg_hr"] or 0),
            }
            for r in rows
        ]

    def get_hre_data(self, user_id: Optional[int] = None,
                     year: Optional[int] = None,
                     month: Optional[int] = None,
                     week_start: Optional[str] = None,
                     activity_types: Optional[list] = None,
                     start: Optional[str] = None,
                     end: Optional[str] = None) -> list[dict]:
        """Return per-activity Heart Rate Efficiency data for the trend chart.

        Returns both speed-based (hre_speed = speed_mph / hr) and power-based
        (hre_power = watts / hr) efficiency values when the data is available.
        Requires at least HR + (speed or power) data per activity.
        """
        where_parts: list = []
        params: list = []

        if user_id is not None:
            where_parts.append("user_id = ?")
            params.append(user_id)

        where_parts.append("src_avg_heartrate > 50")
        where_parts.append(
            "((distance_mi > 0.1 AND src_moving_time_s > 60) OR src_avg_power > 0)"
        )

        ldt = self._local_dt("COALESCE(creation_time_override_s, creation_time_s)")

        if start and end:
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([start, end])
            year = month = week_start = None

        if year:
            where_parts.append(f"strftime('%Y', {ldt}) = ?")
            params.append(str(year))

        if month:
            where_parts.append(f"strftime('%m', {ldt}) = '{month:02d}'")

        if week_start:
            from datetime import date, timedelta
            week_end = (date.fromisoformat(week_start) + timedelta(days=6)).isoformat()
            where_parts.append(f"date({ldt}) BETWEEN ? AND ?")
            params.extend([week_start, week_end])

        type_frag, type_params = self._type_filter_sql(activity_types)
        if type_frag:
            where_parts.append(type_frag)
            params.extend(type_params)

        where = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        rows = self._con.execute(
            f"""SELECT
                    id,
                    COALESCE(creation_time_override_s, creation_time_s) AS ts,
                    COALESCE(local_name, name, '(unnamed)') AS name,
                    local_sport_type,
                    attributes_json,
                    src_avg_heartrate AS hr,
                    distance_mi,
                    src_moving_time_s AS moving_s,
                    src_avg_power AS power_w
                FROM activities
                {where}
                ORDER BY ts ASC""",
            params,
        ).fetchall()

        result = []
        for r in rows:
            act_type = r["local_sport_type"] or ""
            if not act_type:
                try:
                    act_type = parse_attrs(r["attributes_json"]).get("activity", "")
                except Exception:
                    act_type = ""

            hr      = safe_float(r["hr"])
            power_w = safe_float(r["power_w"])
            if hr <= 0:
                continue

            item: dict = {
                "id":            r["id"],
                "ts":            r["ts"],
                "name":          r["name"],
                "activity_type": act_type,
                "hr":            round(hr, 1),
            }

            dist_mi  = safe_float(r["distance_mi"])
            moving_s = safe_float(r["moving_s"])
            if dist_mi > 0.1 and moving_s > 60:
                speed_mph = dist_mi / (moving_s / 3600.0)
                if 0.5 <= speed_mph <= 80:
                    item["speed_mph"]  = round(speed_mph, 2)
                    item["hre_speed"]  = round(speed_mph / hr, 4)

            if power_w > 0:
                item["power_w"]   = round(power_w, 1)
                item["hre_power"] = round(power_w / hr, 4)

            if "hre_speed" in item or "hre_power" in item:
                result.append(item)

        return result

    # ── internal helpers ──────────────────────────────────────────────────

    @staticmethod
    def _local_dt(ts: str = "creation_time_s", off: str = "seconds_from_gmt_at_sync") -> str:
        """SQL for an activity's own local wall-clock time.

        Date buckets must use the time the athlete saw on the clock, not UTC:
        an evening ride in UTC-8 is already the next day in UTC and would be
        counted on the wrong calendar day. Offsets outside the valid ±14h range
        are treated as unknown (0).
        """
        return (f"datetime({ts} + CASE WHEN {off} BETWEEN -50400 AND 50400 "
                f"THEN {off} ELSE 0 END, 'unixepoch')")

    @staticmethod
    def _type_filter_sql(types: Optional[list], alias: str = "") -> tuple:
        """SQL fragment restricting activities to the given Strava sport types.

        attributes_json is a flat alternating array ["key", value, ...]; use json_each
        to locate the "activity" key then grab the next element. Also check
        local_sport_type. Returns ("", []) for an empty list, i.e. no restriction.
        """
        if not types:
            return "", []
        p  = f"{alias}." if alias else ""
        ph = ",".join("?" * len(types))
        frag = (
            f"({p}local_sport_type IN ({ph}) OR ({p}local_sport_type IS NULL AND EXISTS ("
            f"SELECT 1 FROM json_each({p}attributes_json) je "
            f"WHERE je.key % 2 = 0 AND je.value = 'activity' "
            f"AND json_extract({p}attributes_json, '$[' || (je.key+1) || ']') IN ({ph}))))"
        )
        return frag, list(types) + list(types)

    def _build_where(self, search: str, activity_type: str, year: Optional[int],
                     user_id: Optional[int] = None, include_shared: bool = False,
                     user_ids: Optional[list] = None,
                     activity_types: Optional[list] = None):
        where_parts, params = [], []

        # Multi-user filter takes priority over single user_id
        if user_ids:
            placeholders = ','.join('?' * len(user_ids))
            where_parts.append(f"user_id IN ({placeholders})")
            params.extend(user_ids)
        # Single user isolation: show own activities + optionally shared ones from others
        elif user_id is not None:
            if include_shared:
                where_parts.append(
                    "(user_id = ? OR user_id IN "
                    "(SELECT id FROM users WHERE share_activities = 1 AND id != ?))"
                )
                params += [user_id, user_id]
            else:
                where_parts.append("user_id = ?")
                params.append(user_id)

        if search:
            where_parts.append(
                "(name LIKE ? OR json_extract(attributes_json,'$.name') LIKE ?"
                " OR json_extract(attributes_json,'$.notes') LIKE ?)"
            )
            params += [f"%{search}%", f"%{search}%", f"%{search}%"]

        types = activity_types or ([activity_type] if activity_type else None)
        if types:
            frag, frag_params = self._type_filter_sql(types)
            where_parts.append(frag)
            params.extend(frag_params)

        if year:
            where_parts.append(
                f"strftime('%Y', {self._local_dt('COALESCE(creation_time_override_s, creation_time_s)')}) = ?"
            )
            params.append(str(year))

        clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
        return clause, params

    # Valid sort columns → actual DB column names
    _SORT_MAP = {
        "start_time":      "COALESCE(creation_time_override_s, creation_time_s)",
        "creation_time_s": "COALESCE(creation_time_override_s, creation_time_s)",
        "name":            "json_extract(attributes_json,'$.name')",
        "distance_m":      "distance_mi",
        "distance_mi":     "distance_mi",
        "duration":        "src_elapsed_time_s",
        "active_time":     "src_moving_time_s",
        "total_climb_m":   "src_total_climb",
        "avg_speed_mps":   "src_max_speed",
        "avg_heartrate":   "src_avg_heartrate",
        "calories":        "json_extract(attributes_json,'$.calories')",
    }

    def _safe_order(self, sort_by: str, sort_dir: str) -> str:
        col = self._SORT_MAP.get(sort_by, "COALESCE(creation_time_override_s, creation_time_s)")
        direction = "DESC" if sort_dir.lower() == "desc" else "ASC"
        return f"{col} {direction}"

    # ── debug ─────────────────────────────────────────────────────────────


    def update_activity_attrs(self, activity_id: int, updates: dict) -> None:
        """Merge key/value pairs into attributes_json for an activity."""
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            row = con.execute(
                "SELECT attributes_json FROM activities WHERE id=?", (activity_id,)
            ).fetchone()
            if not row:
                return
            try:
                data = json.loads(row[0]) if row[0] else []
            except Exception:
                data = []
            # attributes_json is a flat alternating array: [key, val, key, val, ...]
            d = dict(zip(data[::2], data[1::2]))
            d.update(updates)
            flat = []
            for k, v in d.items():
                flat.append(k)
                flat.append(v)
            con.execute(
                "UPDATE activities SET attributes_json=? WHERE id=?",
                (json.dumps(flat), activity_id)
            )
            con.commit()
        finally:
            con.close()

    def update_activity_local(self, activity_id: int, user_id: int,
                              name: Optional[str] = None,
                              description: Optional[str] = None,
                              visibility: Optional[str] = None,
                              sport_type: Optional[str] = None,
                              gear_id: Optional[str] = None,
                              gear_name: Optional[str] = None,
                              update_gear: bool = False,
                              perceived_exertion: Optional[int] = None,
                              update_perceived_exertion: bool = False) -> None:
        """Store pending local edits for a Strava activity (pushed on next resync)."""
        import time as _time
        cols = ["local_name=?", "local_description=?", "local_visibility=?",
                "local_edited_at=?", "local_sport_type=?"]
        vals: list = [name or None, description, visibility, int(_time.time()),
                      sport_type or None]
        if update_gear:
            cols += ["local_gear_id=?", "local_gear_name=?"]
            vals += [gear_id, gear_name or None]
        if update_perceived_exertion:
            cols += ["perceived_exertion=?"]
            vals += [perceived_exertion]
        vals += [activity_id, user_id]
        self._con.execute(
            f"UPDATE activities SET {', '.join(cols)} WHERE id=? AND user_id=?", vals
        )
        self._con.commit()

    def clear_activity_local_edits(self, activity_id: int) -> None:
        """Clear pending local edits after a successful push to Strava."""
        self._con.execute(
            """UPDATE activities
               SET local_name=NULL, local_description=NULL,
                   local_visibility=NULL, local_edited_at=NULL,
                   local_sport_type=NULL, local_gear_id=NULL, local_gear_name=NULL
               WHERE id=?""",
            (activity_id,),
        )
        self._con.commit()

    def get_last_sync_time(self, user_id: Optional[int] = None,
                           strava_only: bool = False) -> Optional[int]:
        """Return unix timestamp of the most recent activity in the DB.

        strava_only limits it to activities linked to Strava — what Strava's
        "Fetch Most Recent" must start from, so a newer Ride with GPS ride does
        not hide older Strava ones."""
        strava = (" AND strava_activity_id IS NOT NULL AND strava_activity_id != ''"
                  if strava_only else "")
        if user_id is not None:
            row = self._con.execute(
                "SELECT MAX(COALESCE(creation_time_override_s, creation_time_s)) FROM activities WHERE user_id=?"
                + strava,
                (user_id,)
            ).fetchone()
        else:
            row = self._con.execute(
                "SELECT MAX(COALESCE(creation_time_override_s, creation_time_s)) FROM activities WHERE 1=1"
                + strava
            ).fetchone()
        return row[0] if row and row[0] else None

    def raw_tables(self) -> list[str]:

        return [r[0] for r in self._con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()]

    def raw_columns(self, table: str) -> list[dict]:
        return [
            {"cid": r[0], "name": r[1], "type": r[2]}
            for r in self._con.execute(f"PRAGMA table_info('{table}')").fetchall()
        ]

    # ── user profile ──────────────────────────────────────────────────────────

    def _ensure_user_profile_table(self):
        # Per-user profile table (user_profile_v2 supersedes the old single-row user_profile)
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS user_profile_v2 (
                user_id         INTEGER PRIMARY KEY,
                max_hr          INTEGER,
                ftp_watts       INTEGER,
                age             INTEGER,
                weight_lb       REAL,
                use_metric      INTEGER DEFAULT 0,
                autoplay_videos INTEGER DEFAULT 1
            )
        """)
        # Add columns introduced after initial table creation (existing DBs)
        for col, defn in [
            ("autoplay_videos",        "INTEGER DEFAULT 1"),
            ("ui_prefs_json",          "TEXT"),
            ("compare_lookback_years", "INTEGER DEFAULT 0"),
            ("birthday",               "TEXT"),
        ]:
            try:
                self._con.execute(f"ALTER TABLE user_profile_v2 ADD COLUMN {col} {defn}")
            except Exception:
                pass  # column already exists
        # One-time migration: copy the old single-row table into v2 for user_id=1
        try:
            old = self._con.execute(
                "SELECT max_hr, ftp_watts, age, weight_lb, use_metric FROM user_profile WHERE id=1"
            ).fetchone()
            if old:
                self._con.execute("""
                    INSERT OR IGNORE INTO user_profile_v2
                        (user_id, max_hr, ftp_watts, age, weight_lb, use_metric)
                    VALUES (1, ?, ?, ?, ?, ?)
                """, old)
        except Exception:
            pass  # old table absent or already migrated
        self._con.commit()

    def get_user_profile(self, user_id: int) -> dict:
        self._ensure_user_profile_table()
        row = self._con.execute(
            "SELECT max_hr, ftp_watts, age, weight_lb, use_metric, autoplay_videos, compare_lookback_years, birthday FROM user_profile_v2 WHERE user_id=?",
            (user_id,)
        ).fetchone()
        if row:
            return {
                "max_hr":                  row[0],
                "ftp_watts":               row[1],
                "age":                     row[2],
                "weight_lb":               row[3],
                "use_metric":              bool(row[4]),
                "autoplay_videos":         bool(row[5]) if row[5] is not None else True,
                "compare_lookback_years":  row[6] if row[6] is not None else 0,
                "birthday":                row[7],
            }
        return {"max_hr": None, "ftp_watts": None, "age": None, "weight_lb": None,
                "use_metric": False, "autoplay_videos": True, "compare_lookback_years": 0,
                "birthday": None}

    def set_user_profile(self, user_id: int, max_hr=None, ftp_watts=None, age=None,
                         weight_lb=None, use_metric=None, autoplay_videos=None,
                         compare_lookback_years=None, birthday=None):
        self._ensure_user_profile_table()
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute(
                "INSERT OR IGNORE INTO user_profile_v2 (user_id) VALUES (?)", (user_id,)
            )
            con.execute("""
                UPDATE user_profile_v2 SET
                    max_hr                  = COALESCE(?, max_hr),
                    ftp_watts               = COALESCE(?, ftp_watts),
                    age                     = COALESCE(?, age),
                    weight_lb               = COALESCE(?, weight_lb),
                    use_metric              = CASE WHEN ? IS NOT NULL THEN ? ELSE use_metric END,
                    autoplay_videos         = CASE WHEN ? IS NOT NULL THEN ? ELSE autoplay_videos END,
                    compare_lookback_years  = CASE WHEN ? IS NOT NULL THEN ? ELSE compare_lookback_years END,
                    birthday                = CASE WHEN ? IS NOT NULL THEN ? ELSE birthday END
                WHERE user_id=?
            """, (max_hr, ftp_watts, age, weight_lb,
                  use_metric, use_metric,
                  autoplay_videos, autoplay_videos,
                  compare_lookback_years, compare_lookback_years,
                  birthday, birthday,
                  user_id))
            con.commit()
        finally:
            con.close()

    def get_ui_prefs(self, user_id: int) -> dict:
        self._ensure_user_profile_table()
        row = self._con.execute(
            "SELECT ui_prefs_json FROM user_profile_v2 WHERE user_id=?", (user_id,)
        ).fetchone()
        if row and row[0]:
            try:
                import json
                return json.loads(row[0])
            except Exception:
                pass
        return {}

    def set_ui_prefs(self, user_id: int, prefs: dict):
        import json
        self._ensure_user_profile_table()
        con = sqlite3.connect(self.path, timeout=30)
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("INSERT OR IGNORE INTO user_profile_v2 (user_id) VALUES (?)", (user_id,))
            # Merge with existing prefs rather than overwriting
            row = con.execute(
                "SELECT ui_prefs_json FROM user_profile_v2 WHERE user_id=?", (user_id,)
            ).fetchone()
            existing = {}
            if row and row[0]:
                try:
                    existing = json.loads(row[0])
                except Exception:
                    pass
            existing.update(prefs)
            con.execute(
                "UPDATE user_profile_v2 SET ui_prefs_json=? WHERE user_id=?",
                (json.dumps(existing), user_id)
            )
            con.commit()
        finally:
            con.close()

    # ── Segments ──────────────────────────────────────────────────────────────

    def _ensure_segments_table(self):
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS segments (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                name        TEXT NOT NULL,
                activity_id INTEGER NOT NULL,
                start_idx   INTEGER NOT NULL,
                end_idx     INTEGER NOT NULL,
                length_km   REAL,
                min_lat     REAL, max_lat REAL,
                min_lon     REAL, max_lon REAL,
                points_json TEXT,
                created_at  INTEGER DEFAULT (strftime('%s','now'))
            )
        """)
        self._con.commit()

    def save_segment(self, name: str, activity_id: int, start_idx: int, end_idx: int,
                     length_km: float, min_lat: float, max_lat: float,
                     min_lon: float, max_lon: float, points_json: str) -> int:
        self._ensure_segments_table()
        cur = self._con.execute("""
            INSERT INTO segments
              (name, activity_id, start_idx, end_idx, length_km,
               min_lat, max_lat, min_lon, max_lon, points_json)
            VALUES (?,?,?,?,?,?,?,?,?,?)
        """, (name, activity_id, start_idx, end_idx, length_km,
              min_lat, max_lat, min_lon, max_lon, points_json))
        self._con.commit()
        return cur.lastrowid

    def update_segment_name(self, segment_id: int, name: str):
        self._ensure_segments_table()
        self._con.execute("UPDATE segments SET name=? WHERE id=?", (name, segment_id))
        self._con.commit()

    def update_segment(self, segment_id: int, name: str, activity_id: int,
                       start_idx: int, end_idx: int, length_km: float,
                       min_lat: float, max_lat: float, min_lon: float, max_lon: float,
                       points_json: str):
        self._ensure_segments_table()
        self._con.execute("""
            UPDATE segments SET name=?, activity_id=?, start_idx=?, end_idx=?, length_km=?,
                   min_lat=?, max_lat=?, min_lon=?, max_lon=?, points_json=?
            WHERE id=?
        """, (name, activity_id, start_idx, end_idx, length_km,
              min_lat, max_lat, min_lon, max_lon, points_json, segment_id))
        self._con.commit()

    def get_segments_for_activity(self, activity_id: int, current_user_id=None) -> list:
        """Return segments that the activity actually traverses.
        Checks that the activity has GPS points within 200m of the segment's
        start, midpoint, and end — much more accurate than bbox overlap.
        Only includes segments from the current user or users with share_segments=1."""
        import json, math
        self._ensure_segments_table()

        # Quick bbox pre-filter first (cheap)
        # Include segment if: it belongs to current user, or its owner has share_segments=1
        rows = self._con.execute("""
            SELECT s.id, s.name, s.activity_id, s.start_idx, s.end_idx,
                   s.length_km, s.min_lat, s.max_lat, s.min_lon, s.max_lon,
                   s.points_json, s.created_at
            FROM segments s
            JOIN activities a ON a.id = s.activity_id
            WHERE EXISTS (
                SELECT 1 FROM points p WHERE p.track_id = ?
                AND p.latitude_e7  BETWEEN s.min_lat AND s.max_lat
                AND p.longitude_e7 BETWEEN s.min_lon AND s.max_lon
            )
            AND (
                a.user_id = ?
                OR a.user_id IS NULL
                OR EXISTS (SELECT 1 FROM users u WHERE u.id = a.user_id AND u.share_segments = 1)
            )
            ORDER BY s.name
        """, (activity_id, current_user_id)).fetchall()

        if not rows:
            return []

        # Load activity points once for proximity check
        act_pts = self._con.execute(
            "SELECT latitude_e7, longitude_e7 FROM points WHERE track_id=? AND latitude_e7 != 999.0 AND longitude_e7 != 999.0 ORDER BY wall_clock_delta_s",
            (activity_id,)
        ).fetchall()

        if not act_pts:
            return [{**dict(r), 'matched_start_idx': None, 'matched_end_idx': None} for r in rows]

        def closest_idx(lat, lon, pts):
            """Return (index, distance_m) of the closest point in pts to (lat, lon)."""
            cos_l = math.cos(math.radians(lat))
            best_d2, best_i = float("inf"), 0
            for i, p in enumerate(pts):
                d2 = (p[0]-lat)**2 + ((p[1]-lon)*cos_l)**2
                if d2 < best_d2:
                    best_d2, best_i = d2, i
            return best_i, math.sqrt(best_d2) * 111000  # approx metres

        tol_m = 200.0  # must be within 200m of start, mid, and end

        result = []
        for row in rows:
            seg_pts = json.loads(row["points_json"]) if row["points_json"] else []
            if len(seg_pts) < 2:
                result.append(dict(row))
                continue
            start = seg_pts[0]
            end   = seg_pts[-1]
            mid   = seg_pts[len(seg_pts)//2]

            si, sd = closest_idx(start[0], start[1], act_pts)
            mi, md = closest_idx(mid[0],   mid[1],   act_pts)
            ei, ed = closest_idx(end[0],   end[1],   act_pts)

            # All three anchors must be within tolerance AND appear in forward order
            if sd <= tol_m and md <= tol_m and ed <= tol_m and si < mi < ei:
                r = dict(row)
                r['matched_start_idx'] = si
                r['matched_end_idx'] = ei
                result.append(r)

        return result

    def get_segment(self, segment_id: int):
        self._ensure_segments_table()
        row = self._con.execute(
            "SELECT * FROM segments WHERE id=?", (segment_id,)
        ).fetchone()
        return dict(row) if row else None

    def delete_segment(self, segment_id: int):
        self._ensure_segments_table()
        self._con.execute("DELETE FROM segments WHERE id=?", (segment_id,))
        self._con.commit()



    # ── Users ─────────────────────────────────────────────────────────────────

    def _ensure_users_tables(self):
        """Create users and invites tables if they don't exist."""
        self._con.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                email               TEXT UNIQUE NOT NULL,
                username            TEXT NOT NULL,
                password_hash       TEXT,
                strava_athlete_id   TEXT UNIQUE,
                strava_tokens_json  TEXT,
                anthropic_api_key      TEXT,
                strava_client_id       TEXT,
                strava_client_secret   TEXT,
                is_admin               INTEGER NOT NULL DEFAULT 0,
                share_activities    INTEGER NOT NULL DEFAULT 0,
                share_segments      INTEGER NOT NULL DEFAULT 0,
                created_at          INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                invited_by          INTEGER
            );

            CREATE TABLE IF NOT EXISTS invites (
                id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                token               TEXT UNIQUE NOT NULL,
                email               TEXT,
                invited_by_user_id  INTEGER,
                created_at          INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                used_at             INTEGER,
                used_by_user_id     INTEGER
            );

            CREATE TABLE IF NOT EXISTS password_reset_tokens (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                token       TEXT UNIQUE NOT NULL,
                user_id     INTEGER NOT NULL,
                created_at  INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                used_at     INTEGER
            );
        """)
        # Add per-user key columns if missing (migration)
        for col in ("anthropic_api_key TEXT", "strava_client_id TEXT", "strava_client_secret TEXT",
                    "last_active_at INTEGER", "avatar_path TEXT",
                    "rwgps_user_id TEXT", "rwgps_tokens_json TEXT", "rwgps_sync_cursor TEXT"):
            try:
                self._con.execute(f"ALTER TABLE users ADD COLUMN {col}")
                self._con.commit()
            except Exception:
                pass  # column already exists

        self._con.commit()

    def get_user(self, user_id: int) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def get_user_by_email(self, email: str) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute("SELECT * FROM users WHERE email=?", (email.lower(),)).fetchone()
        return dict(row) if row else None

    def get_user_by_username(self, username: str) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT * FROM users WHERE LOWER(username)=?", (username.strip().lower(),)
        ).fetchone()
        return dict(row) if row else None

    def get_user_by_strava_athlete_id(self, athlete_id: str) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT * FROM users WHERE strava_athlete_id=?", (str(athlete_id),)
        ).fetchone()
        return dict(row) if row else None

    def create_user(self, email: str, username: str, password_hash: str = None,
                    strava_athlete_id: str = None, invited_by: int = None,
                    is_admin: bool = False) -> int:
        self._ensure_users_tables()
        import time
        cur = self._con.execute("""
            INSERT INTO users (email, username, password_hash, strava_athlete_id,
                               invited_by, is_admin, created_at)
            VALUES (?,?,?,?,?,?,?)
        """, (email.lower(), username, password_hash, strava_athlete_id,
              invited_by, 1 if is_admin else 0, int(time.time())))
        self._con.commit()
        return cur.lastrowid

    def update_user_strava_tokens(self, user_id: int, tokens: dict):
        import json as json_mod
        self._ensure_users_tables()
        # Always save the token JSON — do this unconditionally so the user is connected
        self._con.execute(
            "UPDATE users SET strava_tokens_json=? WHERE id=?",
            (json_mod.dumps(tokens), user_id)
        )
        # Best-effort: link athlete ID; may fail on UNIQUE conflict (another user has same Strava)
        athlete    = tokens.get("athlete", {})
        athlete_id = str(athlete.get("id", "")) if athlete else None
        if athlete_id:
            try:
                self._con.execute(
                    "UPDATE users SET strava_athlete_id=COALESCE(strava_athlete_id,?) WHERE id=?",
                    (athlete_id, user_id)
                )
            except Exception:
                pass
        self._con.commit()

    def get_user_strava_tokens(self, user_id: int) -> dict:
        import json as json_mod
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT strava_tokens_json FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if row and row[0]:
            try: return json_mod.loads(row[0])
            except Exception: pass
        return {}

    # ── Ride with GPS link ────────────────────────────────────────────────────
    # RWGPS OAuth tokens carry no expiry or refresh token, so the stored JSON is
    # just {"access_token": ..., "user_id": ...}. The sync cursor is RWGPS's own
    # meta.rwgps_datetime from the last sync, passed back as `since`.

    def get_user_rwgps_tokens(self, user_id: int) -> dict:
        import json as json_mod
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT rwgps_tokens_json FROM users WHERE id=?", (user_id,)
        ).fetchone()
        if row and row[0]:
            try: return json_mod.loads(row[0])
            except Exception: pass
        return {}

    def set_user_rwgps(self, user_id: int, tokens: Optional[dict]):
        """Store (or with tokens=None, clear) a user's RWGPS link. Clearing also
        resets the sync cursor so a reconnect starts with a full sync."""
        import json as json_mod
        self._ensure_users_tables()
        if tokens:
            self._con.execute(
                "UPDATE users SET rwgps_tokens_json=?, rwgps_user_id=? WHERE id=?",
                (json_mod.dumps(tokens), str(tokens.get("user_id") or "") or None, user_id))
        else:
            self._con.execute(
                "UPDATE users SET rwgps_tokens_json=NULL, rwgps_user_id=NULL, "
                "rwgps_sync_cursor=NULL WHERE id=?", (user_id,))
        self._con.commit()

    def get_user_by_rwgps_user_id(self, rwgps_user_id) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT * FROM users WHERE rwgps_user_id=?", (str(rwgps_user_id),)
        ).fetchone()
        return dict(row) if row else None

    def set_rwgps_sync_cursor(self, user_id: int, cursor: Optional[str]):
        self._ensure_users_tables()
        self._con.execute("UPDATE users SET rwgps_sync_cursor=? WHERE id=?", (cursor, user_id))
        self._con.commit()

    def update_user_settings(self, user_id: int, **kwargs):
        """Update user settings fields. Allowed: share_activities, share_segments, username, avatar_path."""
        allowed = {"share_activities", "share_segments", "username",
                   "anthropic_api_key", "strava_client_id", "strava_client_secret", "avatar_path"}
        fields  = {k: v for k, v in kwargs.items() if k in allowed}
        if not fields: return
        sets = ", ".join(f"{k}=?" for k in fields)
        self._con.execute(f"UPDATE users SET {sets} WHERE id=?",
                          list(fields.values()) + [user_id])
        self._con.commit()

    def touch_last_active(self, user_id: int):
        import time
        self._con.execute(
            "UPDATE users SET last_active_at=? WHERE id=?",
            (int(time.time()), user_id)
        )
        self._con.commit()

    def list_users(self) -> list:
        self._ensure_users_tables()
        rows = self._con.execute(
            "SELECT id, email, username, is_admin, share_activities, share_segments, "
            "created_at, invited_by, strava_athlete_id, last_active_at, avatar_path FROM users ORDER BY created_at"
        ).fetchall()
        return [dict(r) for r in rows]

    # ── Invites ───────────────────────────────────────────────────────────────

    def create_invite(self, token: str, email: str = "", invited_by_user_id: int = None):
        import time
        self._ensure_users_tables()
        self._con.execute("""
            INSERT INTO invites (token, email, invited_by_user_id, created_at)
            VALUES (?,?,?,?)
        """, (token, email.lower(), invited_by_user_id, int(time.time())))
        self._con.commit()

    def get_invite(self, token: str) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute("SELECT * FROM invites WHERE token=?", (token,)).fetchone()
        return dict(row) if row else None

    def mark_invite_used(self, token: str, used_by_user_id: int):
        import time
        self._con.execute("""
            UPDATE invites SET used_at=?, used_by_user_id=? WHERE token=?
        """, (int(time.time()), used_by_user_id, token))
        self._con.commit()

    def delete_invite(self, token: str):
        self._con.execute("DELETE FROM invites WHERE token=?", (token,))
        self._con.commit()

    def create_password_reset_token(self, user_id: int, token: str):
        import time
        self._ensure_users_tables()
        self._con.execute(
            "INSERT INTO password_reset_tokens (token, user_id, created_at) VALUES (?,?,?)",
            (token, user_id, int(time.time())),
        )
        self._con.commit()

    def get_password_reset_token(self, token: str) -> Optional[dict]:
        self._ensure_users_tables()
        row = self._con.execute(
            "SELECT * FROM password_reset_tokens WHERE token=?", (token,)
        ).fetchone()
        return dict(row) if row else None

    def mark_reset_token_used(self, token: str):
        import time
        self._con.execute(
            "UPDATE password_reset_tokens SET used_at=? WHERE token=?",
            (int(time.time()), token),
        )
        self._con.commit()

    def update_user_password(self, user_id: int, password_hash: str):
        self._ensure_users_tables()
        self._con.execute(
            "UPDATE users SET password_hash=? WHERE id=?", (password_hash, user_id)
        )
        self._con.commit()

    def list_invites(self) -> list:
        self._ensure_users_tables()
        rows = self._con.execute(
            "SELECT * FROM invites ORDER BY created_at DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def delete_user(self, user_id: int) -> dict:
        """
        Permanently delete a user and all their data.
        Returns a summary dict of what was removed.
        """
        self._ensure_users_tables()
        # Collect activity IDs first so we can delete points/laps explicitly
        act_rows = self._con.execute(
            "SELECT id FROM activities WHERE user_id=?", (user_id,)
        ).fetchall()
        act_ids = [r[0] for r in act_rows]

        summary = {"activities": 0, "points": 0, "coach_goals": 0}

        if act_ids:
            ph = ','.join('?' * len(act_ids))
            pts = self._con.execute(
                f"DELETE FROM points WHERE track_id IN ({ph})", act_ids
            ).rowcount
            summary["points"] = pts
            try:
                self._con.execute(f"DELETE FROM laps WHERE track_id IN ({ph})", act_ids)
            except Exception:
                pass
            summary["activities"] = self._con.execute(
                f"DELETE FROM activities WHERE id IN ({ph})", act_ids
            ).rowcount

        # Coach goals — messages cascade via goal_id FK in coach router
        try:
            goal_rows = self._con.execute(
                "SELECT id FROM coach_goals WHERE user_id=?", (user_id,)
            ).fetchall()
            goal_ids = [r[0] for r in goal_rows]
            if goal_ids:
                gph = ','.join('?' * len(goal_ids))
                self._con.execute(f"DELETE FROM coach_messages WHERE goal_id IN ({gph})", goal_ids)
                self._con.execute(f"DELETE FROM coach_goals WHERE id IN ({gph})", goal_ids)
                summary["coach_goals"] = len(goal_ids)
        except Exception:
            pass

        # Training-zones profile
        try:
            self._con.execute("DELETE FROM user_profile_v2 WHERE user_id=?", (user_id,))
        except Exception:
            pass

        # Invites created by this user
        try:
            self._con.execute(
                "DELETE FROM invites WHERE invited_by_user_id=?", (user_id,))
        except Exception:
            pass

        # Finally the user record itself
        self._con.execute("DELETE FROM users WHERE id=?", (user_id,))
        self._con.commit()
        return summary

    def ensure_seed_admin(self, email: str, username: str = "Admin") -> int:
        """Create a seed admin user if no users exist yet. Returns user_id."""
        self._ensure_users_tables()
        count = self._con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        if count > 0:
            user = self.get_user_by_email(email)
            return user["id"] if user else 1
        user_id = self.create_user(
            email=email, username=username, is_admin=True
        )
        return user_id

    # ── User Routes ───────────────────────────────────────────────────────────

    def _ensure_routes_table(self):
        self._con.execute("""
            CREATE TABLE IF NOT EXISTS user_routes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                name        TEXT NOT NULL,
                profile     TEXT NOT NULL DEFAULT 'bicycle',
                points      TEXT NOT NULL,
                distance_km REAL,
                duration_s  REAL,
                climb_m     REAL,
                source      TEXT DEFAULT 'manual',
                strava_id   TEXT,
                created_at  INTEGER NOT NULL
            )
        """)
        # Add columns if missing (migrations for existing tables)
        cols = [r[1] for r in self._con.execute(
            "PRAGMA table_info(user_routes)").fetchall()]
        if 'thumbnail' not in cols:
            self._con.execute(
                "ALTER TABLE user_routes ADD COLUMN thumbnail BLOB")
        if 'starred' not in cols:
            self._con.execute(
                "ALTER TABLE user_routes ADD COLUMN starred INTEGER NOT NULL DEFAULT 0")
        if 'local_starred' not in cols:
            self._con.execute(
                "ALTER TABLE user_routes ADD COLUMN local_starred INTEGER NOT NULL DEFAULT 0")
        self._con.commit()

    def save_route(self, user_id: int, name: str, profile: str, points: list,
                   distance_km: float = None, duration_s: float = None,
                   climb_m: float = None, source: str = 'manual',
                   strava_id: str = None, starred: bool = False,
                   local_starred: bool = False) -> int:
        import json as _json, time as _time
        self._ensure_routes_table()
        cur = self._con.execute("""
            INSERT INTO user_routes
                (user_id, name, profile, points, distance_km, duration_s,
                 climb_m, source, strava_id, starred, local_starred, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
        """, (user_id, name, profile, _json.dumps(points),
              distance_km, duration_s, climb_m, source, strava_id,
              1 if starred else 0, 1 if local_starred else 0, int(_time.time())))
        self._con.commit()
        return cur.lastrowid

    def get_routes(self, user_id: int) -> list:
        import json as _json
        self._ensure_routes_table()
        rows = self._con.execute("""
            SELECT id, name, profile, points, distance_km, duration_s,
                   climb_m, source, strava_id, starred, local_starred, created_at
            FROM user_routes WHERE user_id=? ORDER BY created_at DESC
        """, (user_id,)).fetchall()
        result = []
        for row in rows:
            d = dict(row)
            try:
                all_pts = _json.loads(d['points'])
            except Exception:
                all_pts = []
            # Return a subsample for thumbnail rendering (max 150 points)
            n = len(all_pts)
            if n > 150:
                step = n // 150
                all_pts = all_pts[::step]
            d['points'] = all_pts
            result.append(d)
        return result

    def delete_route(self, route_id: int, user_id: int) -> bool:
        self._ensure_routes_table()
        cur = self._con.execute(
            "DELETE FROM user_routes WHERE id=? AND user_id=?",
            (route_id, user_id))
        self._con.commit()
        return cur.rowcount > 0

    def get_route_thumbnail(self, route_id: int, user_id: int):
        self._ensure_routes_table()
        row = self._con.execute(
            "SELECT thumbnail FROM user_routes WHERE id=? AND user_id=?",
            (route_id, user_id)).fetchone()
        if row and row['thumbnail']:
            return bytes(row['thumbnail'])
        return None

    def save_route_thumbnail(self, route_id: int, user_id: int, data: bytes) -> bool:
        self._ensure_routes_table()
        cur = self._con.execute(
            "UPDATE user_routes SET thumbnail=? WHERE id=? AND user_id=?",
            (data, route_id, user_id))
        self._con.commit()
        return cur.rowcount > 0

    def get_route(self, route_id: int, user_id: int) -> dict | None:
        import json as _json
        self._ensure_routes_table()
        row = self._con.execute("""
            SELECT id, name, profile, points, distance_km, duration_s,
                   climb_m, source, strava_id, created_at
            FROM user_routes WHERE id=? AND user_id=?
        """, (route_id, user_id)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d['points'] = _json.loads(d['points'])
        except Exception:
            d['points'] = []
        return d

    def clear_all_thumbnails(self, user_id: int) -> int:
        self._ensure_routes_table()
        cur = self._con.execute(
            "UPDATE user_routes SET thumbnail=NULL WHERE user_id=?", (user_id,))
        self._con.commit()
        return cur.rowcount

    def update_route(self, route_id: int, user_id: int, name: str, profile: str,
                     points: list, distance_km: float = None,
                     duration_s: float = None, climb_m: float = None) -> bool:
        import json as _json
        self._ensure_routes_table()
        cur = self._con.execute("""
            UPDATE user_routes
            SET name=?, profile=?, points=?, distance_km=?, duration_s=?,
                climb_m=?, thumbnail=NULL
            WHERE id=? AND user_id=?
        """, (name, profile, _json.dumps(points), distance_km, duration_s,
              climb_m, route_id, user_id))
        self._con.commit()
        return cur.rowcount > 0

    def strava_route_exists(self, user_id: int, strava_id: str) -> bool:
        self._ensure_routes_table()
        row = self._con.execute(
            "SELECT 1 FROM user_routes WHERE user_id=? AND strava_id=?",
            (user_id, str(strava_id))).fetchone()
        return row is not None

    def update_route_starred(self, user_id: int, strava_id: str, starred: bool) -> bool:
        self._ensure_routes_table()
        cur = self._con.execute(
            "UPDATE user_routes SET starred=? WHERE user_id=? AND strava_id=?",
            (1 if starred else 0, user_id, str(strava_id)))
        self._con.commit()
        return cur.rowcount > 0

    def set_local_starred(self, route_id: int, user_id: int, starred: bool) -> bool:
        self._ensure_routes_table()
        cur = self._con.execute(
            "UPDATE user_routes SET local_starred=? WHERE id=? AND user_id=?",
            (1 if starred else 0, route_id, user_id))
        self._con.commit()
        return cur.rowcount > 0

    def get_strava_route_ids(self, user_id: int) -> set:
        """Return set of strava_id strings for all Strava-sourced routes for this user."""
        self._ensure_routes_table()
        rows = self._con.execute(
            "SELECT strava_id FROM user_routes WHERE user_id=? AND source='strava' AND strava_id IS NOT NULL",
            (user_id,)).fetchall()
        return {row[0] for row in rows}

    def delete_route_by_strava_id(self, user_id: int, strava_id: str) -> bool:
        self._ensure_routes_table()
        cur = self._con.execute(
            "DELETE FROM user_routes WHERE user_id=? AND strava_id=?",
            (user_id, str(strava_id)))
        self._con.commit()
        return cur.rowcount > 0



