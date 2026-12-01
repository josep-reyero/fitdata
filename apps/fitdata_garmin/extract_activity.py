"""What the index takes from one activity's files: the detail a workout page shows.

    garmin_activities          one row per activity: Garmin's numbers beyond the shared table
                               activities (sport names, maxima, normalized power, temperatures,
                               feel and effort, running dynamics averages, start and end point and
                               the box around the route) and how its detail below was made
    garmin_activity_samples    the activity second by second: heart rate, speed, cadence, power
                               (running power on foot), altitude, distance, temperature and the
                               running dynamics (one row per sample, one column per measure; a
                               measure the activity does not have stays NULL)
    garmin_activity_track      the route: latitude and longitude in degrees, at the same seconds as
                               the samples (only the samples with a GPS fix)
    garmin_activity_hr_zones   time in each heart-rate zone, with the zone's bounds
    garmin_activity_power_zones  time in each power zone, with the zone's bounds in watts
    garmin_activity_power_curve  the best average power over 1 s to 5 h (each duration the
                               activity's power covers), worked out from its power samples
    garmin_activity_laps       the laps as Garmin lists them (or as the FIT file records them)
    garmin_activity_splits     Garmin's typed splits: run, walk and stand; intervals; climbs
    garmin_activity_split_summaries  their totals by type
    garmin_activity_sets       a strength session's sets: exercise, reps, weight, time, rest
    garmin_activity_weather    the weather Garmin reports for the activity
    garmin_activity_gear       the gear used (shoes, bike)
    garmin_activity_personal_records  the personal records the activity set

Sources, best first (a missing or unreadable file falls back to the next):

    samples      derived/records.csv (decoded from the watch's FIT file), else
                 processed/details.json (Garmin Connect's chart series)
    track        the positions of the samples' source, else the polyline of
                 processed/details.json (geoPolylineDTO)
    hr zones     processed/hr_zones.json (Garmin's own time in zones), else
                 derived/time_in_zone.json (the FIT's time-in-zone message for the session), else
                 worked out from the heart-rate samples and the zones of the account
                 (garmin/account/heart_rate_zones.json), else nothing: bounds are never guessed
    power zones  processed/power_zones.json, else derived/time_in_zone.json
    power curve  worked out from the power samples (at least MIN_CURVE_S seconds of them)
    laps         processed/splits.json (lapDTOs, with Garmin's lap type), else derived/laps.csv
    splits       processed/typed_splits.json, else derived/splits.json (the FIT's split messages)
    split sums   processed/split_summaries.json, else the splitSummaries of
                 processed/summary.json, else derived/split_summaries.json
    sets         processed/exercise_sets.json, else derived/sets.json (the FIT's set messages)
    headline     processed/summary.json (summaryDTO), else derived/session.json (the FIT's totals);
                 start and end point from either, else the track's first and last fix; the box
                 from the track, else the FIT session's corners
    weather, gear, personal records
                 processed/weather.json, gear.json and personal_records.json only

Units: Garmin's weather gives degrees Fahrenheit and miles per hour, kept here as degrees Celsius
and km/h; Garmin's JSON gives vertical oscillation and stride length in centimetres, the FIT
millimetres (FIT profile: vertical_oscillation and step_length, mm); its positions are
semicircles (degrees = semicircles * 180 / 2^31). Strength set weights are grams in Garmin's
JSON and kilograms in the FIT; kept in kilograms.

Like extract.py, nothing here raises on odd input: a value that is missing, of the wrong type or
out of range becomes NULL, and a file that cannot be read is left out (logged).
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from itertools import accumulate
from typing import Any, Callable

from .extract import I, N, T, _dict, _dicts, _first, _get, _int, _num, _parse_gmt, _phrase, _text

log = logging.getLogger("fitdata")

R = "REAL"  # degrees of latitude and longitude

# Bump when what is taken from the files changes: every activity is then read again by the next
# index run (its rows are kept only while the files and this number stay the same).
VERSION = 2

# Older activities keep one sample every THINNED_EVERY_S seconds (config activity_seconds_days);
# their track keeps the same seconds, so a route joins its samples on (activity_id, t).
THINNED_EVERY_S = 10
# The most samples kept for one activity (55 hours at one a second); a longer file keeps every
# Nth sample so it stays under this.
MAX_SAMPLES = 200_000
# Detail files larger than this are left out (a real records.csv of a 10-hour activity is ~20 MB).
MAX_FILE_BYTES = 96 * 1024 * 1024
# A sample counts for the time until the next one, but never for more than this (a pause).
MAX_SAMPLE_GAP_S = 10
# The power curve: these durations (seconds), each one the activity's power covers, once it has
# at least MIN_CURVE_S seconds of power.
CURVE_DURATIONS = (1, 5, 10, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 5400, 7200, 10800, 14400, 18000)
MIN_CURVE_S = 60
SEMICIRCLE_DEG = 180 / 2**31

# The files one activity's detail is read from, relative to its folder. Their sizes (with
# activity.json) decide whether the activity is read again.
FILES = ("processed/summary.json", "processed/details.json", "processed/splits.json", "processed/hr_zones.json",
         "processed/power_zones.json", "processed/typed_splits.json", "processed/split_summaries.json",
         "processed/exercise_sets.json", "processed/weather.json", "processed/gear.json",
         "processed/personal_records.json",
         "derived/records.csv", "derived/laps.csv", "derived/session.json", "derived/time_in_zone.json",
         "derived/splits.json", "derived/split_summaries.json", "derived/sets.json")
ZONES_KEY = "garmin/account/heart_rate_zones.json"

# Running dynamics, as columns of the samples (averages on laps and the headline).
DYNAMICS = (("ground_contact_ms", N), ("ground_contact_balance_left_pct", N), ("vertical_oscillation_cm", N),
            ("vertical_ratio_pct", N), ("stride_length_m", N))
_SPLIT_COLUMNS = (("duration_s", N), ("moving_s", N), ("distance_m", N), ("avg_hr", N), ("max_hr", N),
                  ("avg_speed_mps", N), ("max_speed_mps", N), ("avg_power", N), ("ascent_m", N), ("descent_m", N),
                  ("calories", N))

TABLES: dict[str, tuple[tuple[tuple[str, str], ...], tuple[str, ...]]] = {
    "garmin_activities": ((
        ("activity_id", I), ("sport", T), ("sub_sport", T), ("type_name", T),
        ("avg_moving_speed_mps", N), ("max_speed_mps", N), ("min_hr", I), ("max_power", N),
        ("normalized_power", N), ("max_cadence", N), ("min_elevation_m", N), ("max_elevation_m", N),
        ("avg_temperature_c", N), ("min_temperature_c", N), ("max_temperature_c", N),
        ("aerobic_te_message", T), ("anaerobic_te_message", T), ("feel", I), ("feel_label", T),
        ("perceived_effort", N), ("steps", I), ("moderate_minutes", I), ("vigorous_minutes", I),
        ("body_battery_change", I), ("water_estimated_ml", N),
        *((f"avg_{c}", t) for c, t in DYNAMICS),
        ("start_lat", R), ("start_lon", R), ("end_lat", R), ("end_lon", R),
        ("min_lat", R), ("max_lat", R), ("min_lon", R), ("max_lon", R),
        ("samples", I), ("samples_every_s", I), ("samples_source", T), ("track_points", I), ("track_every_s", I),
        ("track_source", T), ("zones_source", T), ("power_zones_source", T), ("laps_source", T),
        ("splits_source", T), ("split_summaries_source", T), ("sets_source", T),
        ("files_digest", T),
    ), ("activity_id",)),
    "garmin_activity_samples": ((
        ("activity_id", I), ("t", I), ("at", T), ("heart_rate", I), ("speed_mps", N), ("cadence", N),
        ("power_w", N), ("altitude_m", N), ("distance_m", N), ("temperature_c", N), *DYNAMICS,
    ), ("activity_id", "t")),
    "garmin_activity_hr_zones": ((
        ("activity_id", I), ("zone", I), ("low_bpm", I), ("high_bpm", I), ("seconds", I),
    ), ("activity_id", "zone")),
    "garmin_activity_laps": ((
        ("activity_id", I), ("lap", I), ("start_s", N), ("duration_s", N), ("distance_m", N), ("avg_hr", N),
        ("max_hr", N), ("avg_speed_mps", N), ("max_speed_mps", N), ("avg_power", N), ("max_power", N),
        ("normalized_power", N), ("avg_cadence", N), ("ascent_m", N), ("descent_m", N), ("calories", N),
        ("type", T), *((f"avg_{c}", t) for c, t in DYNAMICS),
    ), ("activity_id", "lap")),
    "garmin_activity_track": ((
        ("activity_id", I), ("t", I), ("lat", R), ("lon", R),
    ), ("activity_id", "t")),
    "garmin_activity_power_zones": ((
        ("activity_id", I), ("zone", I), ("low_w", I), ("high_w", I), ("seconds", I),
    ), ("activity_id", "zone")),
    "garmin_activity_power_curve": ((
        ("activity_id", I), ("duration_s", I), ("power_w", N), ("start_s", I),
    ), ("activity_id", "duration_s")),
    "garmin_activity_splits": ((
        ("activity_id", I), ("split", I), ("type", T), ("kind", T), ("start_s", N), *_SPLIT_COLUMNS,
    ), ("activity_id", "split")),
    "garmin_activity_split_summaries": ((
        ("activity_id", I), ("type", T), ("kind", T), ("splits", I), *_SPLIT_COLUMNS,
    ), ("activity_id", "type")),
    "garmin_activity_sets": ((
        ("activity_id", I), ("set_number", I), ("type", T), ("category", T), ("exercise", T), ("reps", I),
        ("weight_kg", N), ("duration_s", N), ("rest_s", N), ("start_s", N),
    ), ("activity_id", "set_number")),
    "garmin_activity_weather": ((
        ("activity_id", I), ("issued_at", T), ("temperature_c", N), ("feels_like_c", N), ("dew_point_c", N),
        ("humidity_pct", N), ("wind_speed_kmh", N), ("wind_gust_kmh", N), ("wind_direction_deg", N),
        ("wind_direction", T), ("condition", T),
    ), ("activity_id",)),
    "garmin_activity_gear": ((
        ("activity_id", I), ("n", I), ("gear_uuid", T), ("name", T), ("make", T), ("model", T), ("type", T),
        ("status", T), ("in_use_since", T), ("max_distance_m", N),
    ), ("activity_id", "n")),
    "garmin_activity_personal_records": ((
        ("activity_id", I), ("type_id", I), ("record", T), ("value", N), ("unit", T), ("start_s", N),
    ), ("activity_id", "type_id")),
}
HEADLINE = "garmin_activities"
SAMPLES = "garmin_activity_samples"
ZONES = "garmin_activity_hr_zones"
LAPS = "garmin_activity_laps"
TRACK = "garmin_activity_track"
POWER_ZONES = "garmin_activity_power_zones"
POWER_CURVE = "garmin_activity_power_curve"
SPLITS = "garmin_activity_splits"
SPLIT_SUMMARIES = "garmin_activity_split_summaries"
SETS = "garmin_activity_sets"
WEATHER = "garmin_activity_weather"
GEAR = "garmin_activity_gear"
RECORDS = "garmin_activity_personal_records"
# Tables whose rows are tuples in column order (the long ones); the others' rows are dicts.
POSITIONAL = (SAMPLES, TRACK)
SAMPLE_COLUMNS = tuple(c for c, _ in TABLES[SAMPLES][0])

FEEL = {0: "very weak", 25: "weak", 50: "normal", 75: "strong", 100: "very strong"}
# Garmin's personal record types that are known for certain (garminconnect's documentation of
# get_personal_record): the record's name and the unit of its value. Others keep their type_id and
# value, without a name or unit.
PR_TYPES = {1: ("1 km", "s"), 2: ("1 mile", "s"), 3: ("5 km", "s"), 4: ("10 km", "s"), 5: ("Half marathon", "s"),
            6: ("Marathon", "s"), 7: ("Longest run", "m")}
MPH_TO_KMH = 1.609344


def ddl(name: str) -> list[str]:
    """CREATE TABLE for one of these tables. Every key starts with activity_id, so the primary key
    is also the index for "WHERE activity_id = ..."."""
    cols, key = TABLES[name]
    lines = [f'  "{c}" {t}'.rstrip() + (" NOT NULL" if c in key else "") for c, t in cols]
    lines.append(f'  PRIMARY KEY ({", ".join(chr(34) + k + chr(34) for k in key)})')
    return [f'CREATE TABLE "{name}" (\n' + ",\n".join(lines) + "\n)" + (" WITHOUT ROWID" if len(key) > 1 else "")]


def columns(name: str) -> tuple[str, ...]:
    return tuple(c for c, _ in TABLES[name][0])


# ------------------------------------------------------------------ small readers

def _in(v: Any, lo: float, hi: float) -> int | float | None:
    n = _num(v)
    return n if n is not None and lo <= n <= hi else None


def _cell(v: Any) -> int | float | None:
    """A number from a CSV cell ('' and text that is not a number are None)."""
    if isinstance(v, str):
        v = v.strip()
        if not v or len(v) > 40:
            return None
        try:
            v = float(v) if any(c in v for c in ".eE") else int(v)
        except ValueError:
            try:
                v = float(v)
            except ValueError:
                return None
    return _num(v)


def _r(v: int | float | None, digits: int) -> int | float | None:
    if v is None:
        return None
    out = round(float(v), digits)
    return int(out) if out == int(out) else out


def _scaled(v: Any, factor: float) -> float | None:
    n = _num(v)
    return n * factor if n is not None else None


def _display(key: Any) -> str | None:
    """Garmin's and the FIT's keys as names: trail_running -> Trail running."""
    t = _text(key, 80)
    if not t or t.lower() in ("generic", "all", "invalid", "uncategorized", "unknown"):
        return None
    words = re.sub(r"[_\s]+", " ", t.strip()).lower()
    return words[:1].upper() + words[1:]


def _utc(v: Any) -> datetime | None:
    """A timestamp as naive UTC: FIT's ISO text with an offset, Garmin's GMT text or epoch ms."""
    if isinstance(v, str) and ("+" in v[10:] or v.endswith("Z")):
        try:
            dt = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    return _parse_gmt(v)


def _list(v: Any) -> list:
    """A FIT array field: a list, or the one value the decoder gives for an array of one."""
    if isinstance(v, list):
        return v
    return [] if v is None else [v]


def _point(lat: Any, lon: Any) -> tuple[float | None, float | None]:
    """A GPS fix in degrees (6 decimals, about 0.1 m), or (None, None): out of range, or exactly
    0, 0 (how a watch without a fix fills the fields)."""
    la, lo = _in(lat, -90, 90), _in(lon, -180, 180)
    if la is None or lo is None or (la == 0 and lo == 0):
        return None, None
    return round(float(la), 6), round(float(lo), 6)


def _semi(v: Any) -> float | None:
    return _scaled(v, SEMICIRCLE_DEG)


def _foot(*keys: Any) -> bool:
    """Running, walking and hiking count cadence in steps per minute (the FIT stores strides)."""
    text = " ".join(str(k).lower() for k in keys if isinstance(k, str))
    return any(w in text for w in ("run", "walk", "hik", "trek", "mountaineering"))


def _zone_sport(*keys: Any) -> str:
    text = " ".join(str(k).lower() for k in keys if isinstance(k, str))
    if "run" in text:
        return "RUNNING"
    if "cycl" in text or "bik" in text or "ride" in text:
        return "CYCLING"
    if "swim" in text:
        return "SWIMMING"
    return "DEFAULT"


def _dynamics(gct: Any, balance: Any, vo_cm: Any, ratio: Any, stride_m: Any) -> tuple:
    """Running dynamics in the columns' units, each within what a runner can have."""
    return (_r(_in(gct, 1, 2000), 0), _r(_in(balance, 1, 99), 1), _r(_in(vo_cm, 0.1, 50), 1),
            _r(_in(ratio, 0.1, 50), 1), _r(_in(stride_m, 0.01, 5), 2))


def _garmin_dynamics(d: dict) -> tuple:
    """Garmin's JSON running dynamics (ms, %, cm, %, cm) of a summaryDTO or a lapDTO; it names
    them with or without "avg"."""
    def get(*names: str) -> Any:
        return _first(*(_num(d.get(n)) for n in names))
    return _dynamics(get("groundContactTime", "avgGroundContactTime"),
                     get("groundContactBalanceLeft", "avgGroundContactBalance", "avgGroundContactBalanceLeft"),
                     get("verticalOscillation", "avgVerticalOscillation"),
                     get("verticalRatio", "avgVerticalRatio"),
                     _scaled(get("strideLength", "avgStrideLength"), 0.01))


def _fit_dynamics(r: dict, prefix: str = "") -> tuple:
    """The FIT's running dynamics (ms, %, mm, %, mm) of a record (prefix "") or a lap or session
    ("avg_")."""
    def get(name: str) -> Any:
        return _cell(r.get(prefix + name))
    return _dynamics(get("stance_time"), get("stance_time_balance"), _scaled(get("vertical_oscillation"), 0.1),
                     get("vertical_ratio"), _scaled(get("step_length"), 0.001))


# ------------------------------------------------------------------ one activity

class Files:
    """The activity's files, read on demand through `read(name) -> bytes | None` (None: missing or
    left out), parsed once, and logged once when they cannot be read."""

    def __init__(self, activity_id: Any, read: Callable[[str], bytes | None]) -> None:
        self.activity_id = activity_id
        self._read = read
        self._cache: dict[str, Any] = {}

    def _bytes(self, name: str) -> bytes | None:
        try:
            return self._read(name)
        except Exception as e:  # noqa: BLE001  (a damaged file or object: that part is left out)
            log.warning("index: could not read %s of activity %s (%s); that part of its detail is left out",
                        name, self.activity_id, type(e).__name__)
            return None

    def json(self, name: str) -> Any:
        if name not in self._cache:
            data, out = self._bytes(f"processed/{name}.json" if "/" not in name else name), None
            if data:
                try:
                    out = json.loads(data)
                except (ValueError, RecursionError):
                    log.warning("index: %s of activity %s is not JSON; that part of its detail is left out",
                                name, self.activity_id)
            self._cache[name] = out
        return self._cache[name]

    def csv(self, name: str) -> list[dict[str, str]]:
        if name not in self._cache:
            data, rows = self._bytes(f"derived/{name}"), []
            if data:
                try:
                    reader = csv.DictReader(io.StringIO(data.decode("utf-8", errors="replace"), newline=""))
                    rows = [r for r in reader if isinstance(r, dict)]
                except (csv.Error, ValueError):
                    log.warning("index: %s of activity %s is not a readable CSV; that part of its detail is "
                                "left out", name, self.activity_id)
                    rows = []
            self._cache[name] = rows
        return self._cache[name]


def activity(activity_id: int, manifest: dict, read: Callable[[str], bytes | None], every_s: int = 1,
             account_zones: Any = None) -> dict[str, list]:
    """The rows of every table for one activity. `read(name)` gives one of FILES (bytes, or None
    when it is missing or too large); `every_s` keeps one sample every so many seconds;
    `account_zones` is the parsed garmin/account/heart_rate_zones.json, or None."""
    f = Files(activity_id, read)
    summary = _dict(f.json("summary"))
    dto = _dict(summary.get("summaryDTO")) or summary
    session = _dict(f.json("derived/session.json"))
    type_key = _first(_text(_get(summary, "activityTypeDTO", "typeKey"), 60), _text(manifest.get("type"), 60))
    fit_sport, fit_sub = _text(session.get("sport"), 60), _text(session.get("sub_sport"), 60)
    foot = _foot(fit_sport, type_key)

    start = _first(_parse_gmt(dto.get("startTimeGMT")), _parse_gmt(manifest.get("start_utc")))
    local = _first(_parse_gmt(dto.get("startTimeLocal")), _parse_gmt(manifest.get("start_local")))
    offset = (local - start) if start is not None and local is not None and abs(local - start) <= timedelta(hours=15) \
        else timedelta()

    full, source = _samples_from_records(f.csv("records.csv"), start, foot)
    if not full:
        full, source = _samples_from_details(_dict(f.json("details")), start, foot)
    t0 = start or (full[0][0] if full else None)
    measured = [s for s in full if any(v is not None for v in s[1:-2])]
    samples, every_s = _thin(activity_id, measured, t0, every_s, lambda aid, t, s: (
        aid, t, (s[0] + offset).strftime("%Y-%m-%d %H:%M:%S"), *s[1:-2]))

    fixes, track_source = [s for s in full if s[-2] is not None], source
    if not fixes:
        fixes, track_source = _track_from_polyline(_dict(f.json("details")), start), "polyline"
    track, track_every = _thin(activity_id, fixes, t0, every_s, lambda aid, t, s: (aid, t, s[-2], s[-1]))

    tiz = _session_time_in_zone(f.json("derived/time_in_zone.json"))
    zones, zones_source = _zones_from_garmin(activity_id, f.json("hr_zones"), account_zones, fit_sport, type_key)
    if not zones:
        zones = _zones_from_fit(activity_id, tiz, "time_in_hr_zone", "hr_zone_high_boundary", 300, "low_bpm",
                                "high_bpm")
        zones_source = "fit" if zones else None
    if not zones:
        zones = _zones_from_samples(activity_id, full, account_zones, fit_sport, type_key)
        zones_source = "computed" if zones else None

    power_zones, power_source = _power_zones_from_garmin(activity_id, f.json("power_zones"))
    if not power_zones:
        power_zones = _zones_from_fit(activity_id, tiz, "time_in_power_zone", "power_zone_high_boundary", 5000,
                                      "low_w", "high_w")
        power_source = "fit" if power_zones else None

    laps, laps_source = _laps_from_splits(activity_id, _dict(f.json("splits")), t0)
    if not laps:
        laps = _laps_from_fit(activity_id, f.csv("laps.csv"), t0, foot)
        laps_source = "fit" if laps else None

    splits, splits_source = _splits_from_garmin(activity_id, f.json("typed_splits"), t0), "garmin"
    if not splits:
        splits, splits_source = _splits_from_fit(activity_id, f.json("derived/splits.json"), t0), "fit"
    sums, sums_source = _split_summaries(activity_id, _split_summary_list(f.json("split_summaries")), _GARMIN_SPLIT), \
        "garmin"
    if not sums:
        sums = _split_summaries(activity_id, _dicts(summary.get("splitSummaries")), _GARMIN_SPLIT)
    if not sums:
        sums, sums_source = _split_summaries(activity_id, _dicts(f.json("derived/split_summaries.json")), _FIT_SPLIT), \
            "fit"

    sets, sets_source = _sets_from_garmin(activity_id, f.json("exercise_sets"), t0), "garmin"
    if not sets:
        sets, sets_source = _sets_from_fit(activity_id, f.json("derived/sets.json"), t0), "fit"

    max_cadence = _first(_num(dto.get("maxRunCadence")), _num(dto.get("maxBikeCadence")))
    if max_cadence is None and _num(session.get("max_cadence")) is not None:
        max_cadence = _num(session.get("max_cadence")) * (2 if foot else 1)
    feel = _int(dto.get("directWorkoutFeel"))
    rpe = _in(dto.get("directWorkoutRpe"), 1, 100)
    garmin_dyn, fit_dyn = _garmin_dynamics(dto), _fit_dynamics(session, "avg_")
    headline = {
        "activity_id": activity_id,
        "sport": _first(_display(fit_sport), _display(type_key)),
        "sub_sport": _display(fit_sub),
        "type_name": _display(type_key),
        "avg_moving_speed_mps": _in(dto.get("averageMovingSpeed"), 0, 200),
        "max_speed_mps": _first(_in(dto.get("maxSpeed"), 0, 200), _in(session.get("enhanced_max_speed"), 0, 200),
                                _in(session.get("max_speed"), 0, 200)),
        "min_hr": _int(_in(dto.get("minHR"), 1, 300)),
        "max_power": _first(_in(dto.get("maxPower"), 0, 5000), _in(session.get("max_power"), 0, 5000)),
        "normalized_power": _first(_in(dto.get("normalizedPower"), 0, 5000),
                                   _in(session.get("normalized_power"), 0, 5000)),
        "max_cadence": max_cadence,
        "min_elevation_m": _first(_num(dto.get("minElevation")), _num(session.get("enhanced_min_altitude"))),
        "max_elevation_m": _first(_num(dto.get("maxElevation")), _num(session.get("enhanced_max_altitude"))),
        "avg_temperature_c": _first(_num(dto.get("averageTemperature")), _num(session.get("avg_temperature"))),
        "min_temperature_c": _first(_num(dto.get("minTemperature")), _num(session.get("min_temperature"))),
        "max_temperature_c": _first(_num(dto.get("maxTemperature")), _num(session.get("max_temperature"))),
        "aerobic_te_message": _phrase(dto.get("aerobicTrainingEffectMessage")),
        "anaerobic_te_message": _phrase(dto.get("anaerobicTrainingEffectMessage")),
        "feel": feel if feel is not None and 0 <= feel <= 100 else None,
        "feel_label": FEEL.get(feel) if feel is not None else None,
        "perceived_effort": _r(rpe / 10, 1) if rpe is not None else None,
        "steps": _int(_in(dto.get("steps"), 0, 10**7)),
        "moderate_minutes": _int(_in(dto.get("moderateIntensityMinutes"), 0, 10**5)),
        "vigorous_minutes": _int(_in(dto.get("vigorousIntensityMinutes"), 0, 10**5)),
        "body_battery_change": _int(_in(dto.get("differenceBodyBattery"), -100, 100)),
        "water_estimated_ml": _in(dto.get("waterEstimated"), 0, 10**5),
        **{f"avg_{c}": _first(g, x) for (c, _), g, x in zip(DYNAMICS, garmin_dyn, fit_dyn)},
        **_route(dto, session, fixes),
        "samples": len(samples),
        "samples_every_s": every_s if samples else None,
        "samples_source": source if samples else None,
        "track_points": len(track),
        "track_every_s": track_every if track else None,
        "track_source": track_source if track else None,
        "zones_source": zones_source,
        "power_zones_source": power_source,
        "laps_source": laps_source,
        "splits_source": splits_source if splits else None,
        "split_summaries_source": sums_source if sums else None,
        "sets_source": sets_source if sets else None,
    }
    return {HEADLINE: [headline], SAMPLES: samples, ZONES: zones, LAPS: laps, TRACK: track,
            POWER_ZONES: power_zones, POWER_CURVE: _power_curve(activity_id, full, t0), SPLITS: splits,
            SPLIT_SUMMARIES: sums, SETS: sets, WEATHER: _weather(activity_id, f.json("weather"), offset),
            GEAR: _gear(activity_id, f.json("gear")),
            RECORDS: _personal_records(activity_id, f.json("personal_records"), t0)}


# ------------------------------------------------------------------ samples

# A full-resolution sample: (time as naive UTC, heart_rate, speed, cadence, power, altitude, distance,
# temperature, the five running dynamics, latitude, longitude)
Sample = tuple
_NONE_SAMPLE = (None,) * 12


def _clean(hr: Any, speed: Any, cadence: Any, power: Any, alt: Any, dist: Any, temp: Any) -> tuple:
    return (_int(_in(hr, 1, 300)), _r(_in(speed, 0, 200), 3), _r(_in(cadence, 0, 400), 1),
            _r(_in(power, 0, 5000), 1), _r(_in(alt, -500, 9000), 1), _r(_in(dist, 0, 10**7), 0),
            _r(_in(temp, -60, 70), 1))


def _samples_from_records(rows: list[dict[str, str]], start: datetime | None, foot: bool) -> tuple[list[Sample], str | None]:
    out = []
    for r in rows:
        ts = _utc(r.get("timestamp"))
        if ts is None:
            continue
        cad = _cell(r.get("cadence"))
        if cad is not None:
            cad = (cad + (_cell(r.get("fractional_cadence")) or 0)) * (2 if foot else 1)
        values = _clean(_cell(r.get("heart_rate")),
                        _first(_cell(r.get("enhanced_speed")), _cell(r.get("speed"))), cad, _cell(r.get("power")),
                        _first(_cell(r.get("enhanced_altitude")), _cell(r.get("altitude"))),
                        _cell(r.get("distance")), _cell(r.get("temperature"))) + _fit_dynamics(r)
        point = _point(_semi(_cell(r.get("position_lat"))), _semi(_cell(r.get("position_long"))))
        if any(v is not None for v in values) or point[0] is not None:
            out.append((ts, *values, *point))
    return _plausible(out, start), "fit"


def _metric_indexes(descriptors: Any) -> tuple[dict[str, int], dict[str, str]]:
    """Each metric's place in a row of Garmin's chart series, and its unit's key when given."""
    out: dict[str, int] = {}
    units: dict[str, str] = {}
    for d in _dicts(descriptors):
        idx, key = d.get("metricsIndex"), d.get("key")
        if isinstance(key, str) and isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < 256:
            out[key] = idx
            unit = _text(_get(d, "unit", "key"), 40)
            if unit:
                units[key] = unit.lower()
    return out, units


# A length in Garmin's chart series, in metres per unit; centimetres when the series names none.
_LENGTH_UNITS = {"meter": 1.0, "m": 1.0, "centimeter": 0.01, "cm": 0.01, "millimeter": 0.001, "mm": 0.001}


def _samples_from_details(details: dict, start: datetime | None, foot: bool) -> tuple[list[Sample], str | None]:
    idx, units = _metric_indexes(details.get("metricDescriptors"))
    if not idx or ("directTimestamp" not in idx and not (start and "sumElapsedDuration" in idx)):
        return [], None
    order = ("directDoubleCadence", "directRunCadence", "directBikeCadence") if foot else \
        ("directBikeCadence", "directRunCadence")
    cadence_key = next((k for k in order if k in idx), None)

    def length(key: str, per_metre: float) -> float | None:
        """The metric in the column's unit (per_metre of them in a metre), or None for a unit that is
        not a length."""
        unit = units.get(key, "centimeter")
        return _LENGTH_UNITS[unit] * per_metre if unit in _LENGTH_UNITS else None
    vo_factor, stride_factor = length("directVerticalOscillation", 100), length("directStrideLength", 1)

    def at(row: list, key: str | None) -> Any:
        i = idx.get(key) if key else None
        return row[i] if i is not None and i < len(row) else None
    out = []
    for m in _dicts(details.get("activityDetailMetrics")):
        row = m.get("metrics")
        if not isinstance(row, list):
            continue
        ts = _parse_gmt(at(row, "directTimestamp"))
        if ts is None and start is not None:
            secs = _in(at(row, "sumElapsedDuration"), 0, 10**6)
            ts = start + timedelta(seconds=secs) if secs is not None else None
        if ts is None:
            continue
        values = _clean(at(row, "directHeartRate"), at(row, "directSpeed"), at(row, cadence_key),
                        at(row, "directPower"), at(row, "directElevation"), at(row, "sumDistance"),
                        at(row, "directAirTemperature")) + _dynamics(
            at(row, "directGroundContactTime"), at(row, "directGroundContactBalanceLeft"),
            _scaled(at(row, "directVerticalOscillation"), vo_factor) if vo_factor else None,
            at(row, "directVerticalRatio"),
            _scaled(at(row, "directStrideLength"), stride_factor) if stride_factor else None)
        point = _point(at(row, "directLatitude"), at(row, "directLongitude"))
        if any(v is not None for v in values) or point[0] is not None:
            out.append((ts, *values, *point))
    return _plausible(out, start), "garmin"


def _track_from_polyline(details: dict, start: datetime | None) -> list[Sample]:
    """Positions from the polyline of Garmin's details (geoPolylineDTO), when its chart series has
    none: (time, no measures, latitude, longitude)."""
    out = []
    for p in _dicts(_get(details, "geoPolylineDTO", "polyline")):
        ts, point = _parse_gmt(p.get("time")), _point(p.get("lat"), p.get("lon"))
        if ts is not None and point[0] is not None:
            out.append((ts, *_NONE_SAMPLE, *point))
    return _plausible(out, start)


def _plausible(samples: list[Sample], start: datetime | None) -> list[Sample]:
    """In time order, without samples far from the activity (a broken clock: more than a day
    before its start or two days after it)."""
    samples.sort(key=lambda s: s[0])
    if start is not None:
        samples = [s for s in samples if start - timedelta(days=1) <= s[0] <= start + timedelta(days=2)]
    return samples


def _thin(activity_id: int, samples: list[Sample], t0: datetime | None, every_s: int,
          row: Callable[[int, int, Sample], tuple]) -> tuple[list[tuple], int]:
    """Rows made by `row` from the first sample of each `every_s` seconds (more, for a file longer
    than MAX_SAMPLES of them), and the step kept."""
    if not samples or t0 is None:
        return [], every_s
    every = max(1, every_s)
    span = (samples[-1][0] - samples[0][0]).total_seconds()
    while span / every > MAX_SAMPLES:
        every *= 2
    out, last = [], None
    for s in samples:
        t = int(round((s[0] - t0).total_seconds()))
        bucket = t // every
        if bucket == last:
            continue
        last = bucket
        out.append(row(activity_id, t, s))
    return out, every


# ------------------------------------------------------------------ the route

def _route(dto: dict, session: dict, fixes: list[Sample]) -> dict[str, float | None]:
    """Start and end point and the box around the route, in degrees."""
    start = _point(dto.get("startLatitude"), dto.get("startLongitude"))
    if start[0] is None:
        start = _point(_semi(session.get("start_position_lat")), _semi(session.get("start_position_long")))
    end = _point(dto.get("endLatitude"), dto.get("endLongitude"))
    if end[0] is None:
        end = _point(_semi(session.get("end_position_lat")), _semi(session.get("end_position_long")))
    if fixes:
        start = start if start[0] is not None else (fixes[0][-2], fixes[0][-1])
        end = end if end[0] is not None else (fixes[-1][-2], fixes[-1][-1])
        lats, lons = [s[-2] for s in fixes], [s[-1] for s in fixes]
        box = (min(lats), max(lats), min(lons), max(lons))
    else:
        sw = _point(_semi(session.get("swc_lat")), _semi(session.get("swc_long")))
        ne = _point(_semi(session.get("nec_lat")), _semi(session.get("nec_long")))
        box = (sw[0], ne[0], sw[1], ne[1]) if sw[0] is not None and ne[0] is not None else (None,) * 4
    return {"start_lat": start[0], "start_lon": start[1], "end_lat": end[0], "end_lon": end[1],
            "min_lat": box[0], "max_lat": box[1], "min_lon": box[2], "max_lon": box[3]}


# ------------------------------------------------------------------ heart-rate and power zones

def _account_floors(account_zones: Any, *sport_keys: Any) -> tuple[list[int], int | None] | None:
    """The account's zone floors (zone 1 to 5) and its maximum heart rate, for the activity's sport
    (else the default zones). None when the account file has no usable zones."""
    entries = _dicts(account_zones) or ([account_zones] if isinstance(account_zones, dict) else [])
    want = _zone_sport(*sport_keys)
    entry = next((e for e in entries if e.get("sport") == want), None) or \
        next((e for e in entries if e.get("sport") in ("DEFAULT", None)), None)
    if entry is None:
        return None
    floors = [_int(_in(entry.get(f"zone{z}Floor"), 1, 300)) for z in range(1, 6)]
    if any(x is None for x in floors) or floors != sorted(set(floors)):
        return None
    top = _int(_in(entry.get("maxHeartRateUsed"), 1, 300))
    return floors, top if top is not None and top >= floors[-1] else None


def _bounds(lows: list[int | None], top: int | None) -> list[int | None]:
    """Each zone's highest value: one below the next zone's floor; the last one's is the maximum."""
    highs = []
    for i, low in enumerate(lows):
        nxt = lows[i + 1] if i + 1 < len(lows) else None
        highs.append(nxt - 1 if nxt is not None and low is not None and nxt > low else
                     (top if i + 1 == len(lows) else None))
    return highs


def _garmin_zones(data: Any, hi: int) -> tuple[list[int], list[int | None], list[Any]]:
    """Garmin's time in zones (hrTimeInZones, powerTimeInZones): zone numbers, floors, seconds."""
    zones: dict[int, dict] = {}
    for z in _dicts(data):
        n = _int(z.get("zoneNumber"))
        if n is None or not 1 <= n <= 10 or n in zones:
            continue
        zones[n] = {"low": _int(_in(z.get("zoneLowBoundary"), 0, hi)), "secs": _in(z.get("secsInZone"), 0, 10**6)}
    order = sorted(zones)
    return order, [zones[n]["low"] for n in order], [zones[n]["secs"] for n in order]


def _zones_from_garmin(activity_id: int, data: Any, account_zones: Any, *sport_keys: Any) -> tuple[list[dict], str | None]:
    order, lows, secs = _garmin_zones(data, 300)
    if not order:
        return [], None
    lows = [x if x is None or x >= 1 else None for x in lows]
    acct = _account_floors(account_zones, *sport_keys)
    # The account's maximum closes the top zone only when its zones are the ones Garmin used here.
    top = acct[1] if acct and order == [1, 2, 3, 4, 5] and acct[0] == lows else None
    highs = _bounds(lows, top)
    return [{"activity_id": activity_id, "zone": n, "low_bpm": lows[i], "high_bpm": highs[i],
             "seconds": _int(secs[i])} for i, n in enumerate(order)], "garmin"


def _power_zones_from_garmin(activity_id: int, data: Any) -> tuple[list[dict], str | None]:
    order, lows, secs = _garmin_zones(data, 5000)
    if not order:
        return [], None
    highs = _bounds(lows, None)  # the top zone has no upper bound
    return [{"activity_id": activity_id, "zone": n, "low_w": lows[i], "high_w": highs[i], "seconds": _int(secs[i])}
            for i, n in enumerate(order)], "garmin"


def _session_time_in_zone(data: Any) -> dict:
    """The FIT's time-in-zone message for the whole session (others refer to laps)."""
    msgs = _dicts(data)
    return next((m for m in msgs if m.get("reference_mesg") == "session"), None) or \
        next((m for m in msgs if m.get("reference_mesg") is None), None) or {}


def _zones_from_fit(activity_id: int, tiz: dict, times_key: str, bounds_key: str, hi: int, low_col: str,
                    high_col: str) -> list[dict]:
    """Zones 1 to N of the FIT's time-in-zone message: its first value is the time below zone 1,
    and each boundary is the highest value of its zone (zone n runs from boundary n-1 + 1 to
    boundary n)."""
    times, bounds = _list(tiz.get(times_key)), _list(tiz.get(bounds_key))
    if len(times) < 2 or len(bounds) != len(times):
        return []
    rows = []
    for n in range(1, min(len(times), 11)):
        below, top = _int(_in(bounds[n - 1], 0, hi)), _int(_in(bounds[n], 0, hi))
        rows.append({"activity_id": activity_id, "zone": n, low_col: below + 1 if below is not None else None,
                     high_col: top, "seconds": _int(_in(times[n], 0, 10**6))})
    return rows if any(r["seconds"] for r in rows) else []


def _zones_from_samples(activity_id: int, samples: list[Sample], account_zones: Any, *sport_keys: Any) -> list[dict]:
    acct = _account_floors(account_zones, *sport_keys)
    beats = [(s[0], s[1]) for s in samples if s[1] is not None]
    if acct is None or not beats:
        return []
    floors, top = acct
    secs = [0.0] * 5
    for i, (ts, hr) in enumerate(beats):
        gap = (beats[i + 1][0] - ts).total_seconds() if i + 1 < len(beats) else 1.0
        zone = sum(1 for f in floors if hr >= f)
        if zone:
            secs[zone - 1] += min(max(gap, 0.0), MAX_SAMPLE_GAP_S)
    highs = _bounds(list(floors), top)
    return [{"activity_id": activity_id, "zone": z + 1, "low_bpm": floors[z], "high_bpm": highs[z],
             "seconds": int(round(secs[z]))} for z in range(5)]


# ------------------------------------------------------------------ power curve

def _power_curve(activity_id: int, samples: list[Sample], t0: datetime | None) -> list[dict]:
    """The best average power for each of CURVE_DURATIONS, from the full-resolution power samples:
    each sample holds its power until the next one, for at most MAX_SAMPLE_GAP_S seconds (a longer
    gap is a pause and is left out), so a curve is the same however the samples are kept."""
    watts = [(s[0], s[4]) for s in samples if s[4] is not None]
    if t0 is None or not watts:
        return []
    series: list[float] = []
    offsets: list[int] = []
    for i, (ts, w) in enumerate(watts):
        gap = (watts[i + 1][0] - ts).total_seconds() if i + 1 < len(watts) else 1.0
        n = max(1, min(int(round(gap)), MAX_SAMPLE_GAP_S))
        t = int(round((ts - t0).total_seconds()))
        series += [float(w)] * n
        offsets += range(t, t + n)
    if len(series) < MIN_CURVE_S:
        return []
    sums = [0.0, *accumulate(series)]
    out = []
    for d in CURVE_DURATIONS:
        if d > len(series):
            break
        best, at = max((sums[i + d] - sums[i], -i) for i in range(len(series) - d + 1))  # the earliest best
        at = -at
        out.append({"activity_id": activity_id, "duration_s": d, "power_w": _r(best / d, 1), "start_s": offsets[at]})
    return out


# ------------------------------------------------------------------ laps

def _offset_s(ts: datetime | None, t0: datetime | None) -> int | float | None:
    if ts is None or t0 is None:
        return None
    return _r((ts - t0).total_seconds(), 1)


def _laps_from_splits(activity_id: int, splits: dict, t0: datetime | None) -> tuple[list[dict], str | None]:
    out = []
    for i, lap in enumerate(_dicts(splits.get("lapDTOs"))):
        row = {
            "activity_id": activity_id, "lap": i + 1,
            "start_s": _offset_s(_parse_gmt(lap.get("startTimeGMT")), t0),
            "duration_s": _in(lap.get("duration"), 0, 10**6),
            "distance_m": _in(lap.get("distance"), 0, 10**7),
            "avg_hr": _in(lap.get("averageHR"), 1, 300), "max_hr": _in(lap.get("maxHR"), 1, 300),
            "avg_speed_mps": _in(lap.get("averageSpeed"), 0, 200), "max_speed_mps": _in(lap.get("maxSpeed"), 0, 200),
            "avg_power": _in(lap.get("averagePower"), 0, 5000), "max_power": _in(lap.get("maxPower"), 0, 5000),
            "normalized_power": _in(lap.get("normalizedPower"), 0, 5000),
            "avg_cadence": _first(_in(lap.get("averageRunCadence"), 0, 400), _in(lap.get("averageBikeCadence"), 0, 400)),
            "ascent_m": _in(lap.get("elevationGain"), 0, 10**5), "descent_m": _in(lap.get("elevationLoss"), 0, 10**5),
            "calories": _in(lap.get("calories"), 0, 10**5),
            "type": (_text(lap.get("intensityType"), 40) or "").lower() or None,
            **{f"avg_{c}": v for (c, _), v in zip(DYNAMICS, _garmin_dynamics(lap))},
        }
        out.append(row)
    return out, ("garmin" if out else None)


def _laps_from_fit(activity_id: int, rows: list[dict[str, str]], t0: datetime | None, foot: bool) -> list[dict]:
    out = []
    for i, r in enumerate(rows):
        cad = _cell(r.get("avg_cadence"))
        if cad is not None:
            cad = _r((cad + (_cell(r.get("avg_fractional_cadence")) or 0)) * (2 if foot else 1), 1)
        out.append({
            "activity_id": activity_id, "lap": i + 1,
            "start_s": _offset_s(_utc(r.get("start_time")), t0),
            "duration_s": _in(_first(_cell(r.get("total_timer_time")), _cell(r.get("total_elapsed_time"))), 0, 10**6),
            "distance_m": _in(_cell(r.get("total_distance")), 0, 10**7),
            "avg_hr": _in(_cell(r.get("avg_heart_rate")), 1, 300), "max_hr": _in(_cell(r.get("max_heart_rate")), 1, 300),
            "avg_speed_mps": _in(_first(_cell(r.get("enhanced_avg_speed")), _cell(r.get("avg_speed"))), 0, 200),
            "max_speed_mps": _in(_first(_cell(r.get("enhanced_max_speed")), _cell(r.get("max_speed"))), 0, 200),
            "avg_power": _in(_cell(r.get("avg_power")), 0, 5000), "max_power": _in(_cell(r.get("max_power")), 0, 5000),
            "normalized_power": _in(_cell(r.get("normalized_power")), 0, 5000),
            "avg_cadence": _in(cad, 0, 400),
            "ascent_m": _in(_cell(r.get("total_ascent")), 0, 10**5),
            "descent_m": _in(_cell(r.get("total_descent")), 0, 10**5),
            "calories": _in(_cell(r.get("total_calories")), 0, 10**5),
            "type": (_text(r.get("intensity"), 40) or "").lower() or None,
            **{f"avg_{c}": v for (c, _), v in zip(DYNAMICS, _fit_dynamics(r, "avg_"))},
        })
    return out


# ------------------------------------------------------------------ typed splits and their totals

def _split_kind(key: str | None) -> str | None:
    """Garmin's and the FIT's split type as a plain word: rwd_run -> run, interval_warmup ->
    warmup, climb_active -> climb, ski_run_split -> ski run."""
    if not key:
        return None
    k = key.lower()
    for prefix in ("rwd_", "interval_"):
        if k.startswith(prefix) and len(k) > len(prefix):
            k = k[len(prefix):]
    k = re.sub(r"_split$", "", k)
    if k.endswith("_active") and k != "_active":
        k = k[: -len("_active")]
    return k.replace("_", " ") or None


# Where the columns of a split are in Garmin's JSON and in the FIT's split messages.
_GARMIN_SPLIT = {"type": ("splitType", "type", "typeKey"), "splits": ("noOfSplits", "numberOfSplits"),
                 "start": ("startTimeGMT",), "duration_s": ("duration", "elapsedDuration"),
                 "moving_s": ("movingDuration",), "distance_m": ("distance",), "avg_hr": ("averageHR",),
                 "max_hr": ("maxHR",), "avg_speed_mps": ("averageSpeed",), "max_speed_mps": ("maxSpeed",),
                 "avg_power": ("averagePower",), "ascent_m": ("elevationGain",), "descent_m": ("elevationLoss",),
                 "calories": ("calories",)}
_FIT_SPLIT = {"type": ("split_type",), "splits": ("num_splits",), "start": ("start_time",),
              "duration_s": ("total_timer_time", "total_elapsed_time"), "moving_s": ("total_moving_time",),
              "distance_m": ("total_distance",), "avg_hr": ("avg_heart_rate",), "max_hr": ("max_heart_rate",),
              "avg_speed_mps": ("avg_speed",), "max_speed_mps": ("max_speed",), "avg_power": ("avg_power",),
              "ascent_m": ("total_ascent",), "descent_m": ("total_descent",), "calories": ("total_calories",)}
_SPLIT_RANGES = {"duration_s": 10**6, "moving_s": 10**6, "distance_m": 10**7, "avg_hr": 300, "max_hr": 300,
                 "avg_speed_mps": 200, "max_speed_mps": 200, "avg_power": 5000, "ascent_m": 10**5,
                 "descent_m": 10**5, "calories": 10**5}


def _split_values(d: dict, names: dict[str, tuple[str, ...]]) -> dict[str, Any]:
    def get(col: str) -> Any:
        return _first(*(d.get(k) for k in names[col]))
    out = {c: _in(get(c), 1 if c in ("avg_hr", "max_hr") else 0, hi) for c, hi in _SPLIT_RANGES.items()}
    key = _text(get("type"), 60)
    out["type"] = key.lower() if key else None
    out["kind"] = _split_kind(key)
    return out


def _split_list(data: Any) -> list[dict]:
    d = _dict(data) if not isinstance(data, list) else {}
    return _dicts(data) or _dicts(d.get("splits")) or _dicts(d.get("typedSplits"))


def _splits_from_garmin(activity_id: int, data: Any, t0: datetime | None) -> list[dict]:
    out = []
    for s in _split_list(data):
        row = _split_values(s, _GARMIN_SPLIT)
        if row["type"] is None:
            continue
        out.append({"activity_id": activity_id, "split": len(out) + 1,
                    "start_s": _offset_s(_parse_gmt(s.get("startTimeGMT")), t0), **row})
    return out


def _splits_from_fit(activity_id: int, data: Any, t0: datetime | None) -> list[dict]:
    out = []
    for s in sorted(_dicts(data), key=lambda m: _num(m.get("message_index")) or 0):
        row = _split_values(s, _FIT_SPLIT)
        if row["type"] is None:
            continue
        out.append({"activity_id": activity_id, "split": len(out) + 1,
                    "start_s": _offset_s(_utc(s.get("start_time")), t0), **row})
    return out


def _split_summary_list(data: Any) -> list[dict]:
    d = _dict(data) if not isinstance(data, list) else {}
    return _dicts(data) or _dicts(d.get("splitSummaries"))


def _split_summaries(activity_id: int, items: list[dict], names: dict[str, tuple[str, ...]]) -> list[dict]:
    out: dict[str, dict] = {}
    for s in items:
        row = _split_values(s, names)
        if row["type"] is None or row["type"] in out:
            continue
        count = _first(*(s.get(k) for k in names["splits"]))
        out[row["type"]] = {"activity_id": activity_id, "splits": _int(_in(count, 0, 10**5)), **row}
    return list(out.values())


# ------------------------------------------------------------------ strength sets

def _sets_rows(activity_id: int, items: list[dict]) -> list[dict]:
    """Number the sets and give each active set the rest that follows it."""
    for i, row in enumerate(items):
        row["activity_id"], row["set_number"] = activity_id, i + 1
        nxt = items[i + 1] if i + 1 < len(items) else None
        row["rest_s"] = nxt["duration_s"] if row["type"] == "active" and nxt and nxt["type"] == "rest" else None
    return items


def _sets_from_garmin(activity_id: int, data: Any, t0: datetime | None) -> list[dict]:
    items = []
    for s in _dicts(_dict(data).get("exerciseSets")):
        exercises = [e for e in _dicts(s.get("exercises")) if _text(e.get("category"), 80)]
        best = max(exercises, key=lambda e: _num(e.get("probability")) or 0, default={})
        weight = _in(s.get("weight"), 0, 10**6)  # grams
        items.append({"type": (_text(s.get("setType"), 20) or "").lower() or None,
                      "category": _display(best.get("category")), "exercise": _display(best.get("name")),
                      "reps": _int(_in(s.get("repetitionCount"), 0, 10**4)),
                      "weight_kg": _r(weight / 1000, 2) if weight is not None else None,
                      "duration_s": _r(_in(s.get("duration"), 0, 10**5), 1),
                      "start_s": _offset_s(_parse_gmt(s.get("startTime")), t0)})
    return _sets_rows(activity_id, items)


def _fit_exercise(category: Any, subtype: Any) -> tuple[str | None, str | None]:
    """The FIT's exercise category and its exercise name (FIT profile: <category>_exercise_name)."""
    cat = next((c for c in _list(category) if isinstance(c, str)), None)
    sub = next((_int(x) for x in _list(subtype) if _num(x) is not None), None)
    if cat is None:
        return None, None
    try:
        from garmin_fit_sdk import Profile
        name = Profile["types"].get(f"{cat}_exercise_name", {}).get(sub) if sub is not None else None
    except Exception:  # noqa: BLE001  (an SDK without that profile: the category is enough)
        name = None
    return _display(cat), _display(name)


def _sets_from_fit(activity_id: int, data: Any, t0: datetime | None) -> list[dict]:
    items = []
    for s in sorted(_dicts(data), key=lambda m: _num(m.get("message_index")) or 0):
        category, exercise = _fit_exercise(s.get("category"), s.get("category_subtype"))
        items.append({"type": (_text(s.get("set_type"), 20) or "").lower() or None, "category": category,
                      "exercise": exercise, "reps": _int(_in(s.get("repetitions"), 0, 10**4)),
                      "weight_kg": _r(_in(s.get("weight"), 0, 1000), 2),
                      "duration_s": _r(_in(s.get("duration"), 0, 10**5), 1),
                      "start_s": _offset_s(_utc(s.get("start_time")), t0)})
    return _sets_rows(activity_id, items)


# ------------------------------------------------------------------ weather, gear, records

def _weather(activity_id: int, data: Any, offset: timedelta) -> list[dict]:
    """Garmin's weather for the activity (°F and mph), in °C and km/h."""
    w = _dict(data)

    def celsius(key: str) -> float | None:
        f = _in(w.get(key), -80, 140)
        return _r((f - 32) * 5 / 9, 1) if f is not None else None

    def kmh(key: str) -> float | None:
        v = _in(w.get(key), 0, 300)
        return _r(v * MPH_TO_KMH, 1) if v is not None else None
    issued = _utc(w.get("issueDate"))
    compass = _text(w.get("windDirectionCompassPoint"), 4)
    row = {"activity_id": activity_id,
           "issued_at": (issued + offset).strftime("%Y-%m-%d %H:%M") if issued is not None else None,
           "temperature_c": celsius("temp"), "feels_like_c": celsius("apparentTemp"),
           "dew_point_c": celsius("dewPoint"), "humidity_pct": _in(w.get("relativeHumidity"), 0, 100),
           "wind_speed_kmh": kmh("windSpeed"), "wind_gust_kmh": kmh("windGust"),
           "wind_direction_deg": _in(w.get("windDirection"), 0, 360),
           "wind_direction": compass.upper() if compass else None,
           "condition": _text(_get(w, "weatherTypeDTO", "desc"), 80)}
    return [row] if any(v is not None for k, v in row.items() if k not in ("activity_id", "issued_at")) else []


def _gear(activity_id: int, data: Any) -> list[dict]:
    out = []
    for g in _dicts(data) or ([data] if isinstance(data, dict) and data.get("uuid") else []):
        make, model = _text(g.get("gearMakeName"), 80), _text(g.get("gearModelName"), 80)
        name = _first(_text(g.get("displayName"), 120), _text(g.get("customMakeModel"), 120),
                      " ".join(x for x in (make, model) if x) or None)
        since = _parse_gmt(g.get("dateBegin"))
        out.append({"activity_id": activity_id, "n": len(out) + 1, "gear_uuid": _text(g.get("uuid"), 64),
                    "name": name, "make": make, "model": model, "type": _text(g.get("gearTypeName"), 40),
                    "status": (_text(g.get("gearStatusName"), 20) or "").lower() or None,
                    "in_use_since": since.strftime("%Y-%m-%d") if since else None,
                    "max_distance_m": _in(g.get("maximumMeters"), 0, 10**8) or None})
    return out


def _personal_records(activity_id: int, data: Any, t0: datetime | None) -> list[dict]:
    out: dict[int, dict] = {}
    for p in _dicts(data):
        type_id = _int(_in(p.get("typeId"), 0, 10**6))
        owner = _int(p.get("activityId"))
        if type_id is None or type_id in out or (owner is not None and str(owner) != str(activity_id)):
            continue
        name, unit = PR_TYPES.get(type_id, (None, None))
        out[type_id] = {"activity_id": activity_id, "type_id": type_id, "record": name, "unit": unit,
                        "value": _in(p.get("value"), 0, 10**9),
                        "start_s": _offset_s(_parse_gmt(p.get("prStartTimeGmt")), t0)}
    return list(out.values())
