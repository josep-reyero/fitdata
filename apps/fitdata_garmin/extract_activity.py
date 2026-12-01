"""What the index takes from one activity's files: the detail a workout page shows.

    garmin_activities         one row per activity: Garmin's numbers beyond the shared table
                              activities (sport names, maxima, normalized power, temperatures,
                              feel and effort, ...) and how its detail below was made
    garmin_activity_samples   the activity second by second: heart rate, speed, cadence, power,
                              altitude, distance, temperature (one row per sample, one column per
                              measure; a measure the activity does not have stays NULL)
    garmin_activity_hr_zones  time in each heart-rate zone, with the zone's bounds
    garmin_activity_laps      the laps as Garmin lists them (or as the FIT file records them)

Sources, best first (a missing or unreadable file falls back to the next):

    samples   derived/records.csv (decoded from the watch's FIT file), else processed/details.json
              (Garmin Connect's chart series)
    hr zones  processed/hr_zones.json (Garmin's own time in zones), else worked out from the
              heart-rate samples and the zones of the account (garmin/account/heart_rate_zones.json),
              else nothing: bounds are never guessed
    laps      processed/splits.json (lapDTOs, with Garmin's lap type), else derived/laps.csv
    headline  processed/summary.json (summaryDTO), else derived/session.json (the FIT's totals)

No position is kept: the FIT's and Garmin's latitude and longitude stay in the files and never
enter the index. Like extract.py, nothing here raises on odd input: a value that is missing, of
the wrong type or out of range becomes NULL, and a file that cannot be read is left out (logged).
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from .extract import I, N, T, _dict, _dicts, _first, _get, _int, _num, _parse_gmt, _phrase, _text

log = logging.getLogger("fitdata")

# Bump when what is taken from the files changes: every activity is then read again by the next
# index run (its rows are kept only while the files and this number stay the same).
VERSION = 1

# Older activities keep one sample every THINNED_EVERY_S seconds (config activity_seconds_days).
THINNED_EVERY_S = 10
# The most samples kept for one activity (55 hours at one a second); a longer file keeps every
# Nth sample so it stays under this.
MAX_SAMPLES = 200_000
# Detail files larger than this are left out (a real records.csv of a 10-hour activity is ~20 MB).
MAX_FILE_BYTES = 96 * 1024 * 1024
# A sample counts for the time until the next one, but never for more than this (a pause).
MAX_SAMPLE_GAP_S = 10

# The files one activity's detail is read from, relative to its folder. Their sizes (with
# activity.json) decide whether the activity is read again.
FILES = ("processed/summary.json", "processed/details.json", "processed/splits.json", "processed/hr_zones.json",
         "derived/records.csv", "derived/laps.csv", "derived/session.json")
ZONES_KEY = "garmin/account/heart_rate_zones.json"

TABLES: dict[str, tuple[tuple[tuple[str, str], ...], tuple[str, ...]]] = {
    "garmin_activities": ((
        ("activity_id", I), ("sport", T), ("sub_sport", T), ("type_name", T),
        ("avg_moving_speed_mps", N), ("max_speed_mps", N), ("min_hr", I), ("max_power", N),
        ("normalized_power", N), ("max_cadence", N), ("min_elevation_m", N), ("max_elevation_m", N),
        ("avg_temperature_c", N), ("min_temperature_c", N), ("max_temperature_c", N),
        ("aerobic_te_message", T), ("anaerobic_te_message", T), ("feel", I), ("feel_label", T),
        ("perceived_effort", N), ("steps", I), ("moderate_minutes", I), ("vigorous_minutes", I),
        ("body_battery_change", I), ("water_estimated_ml", N),
        ("samples", I), ("samples_every_s", I), ("samples_source", T), ("zones_source", T), ("laps_source", T),
        ("files_digest", T),
    ), ("activity_id",)),
    "garmin_activity_samples": ((
        ("activity_id", I), ("t", I), ("at", T), ("heart_rate", I), ("speed_mps", N), ("cadence", N),
        ("power_w", N), ("altitude_m", N), ("distance_m", N), ("temperature_c", N),
    ), ("activity_id", "t")),
    "garmin_activity_hr_zones": ((
        ("activity_id", I), ("zone", I), ("low_bpm", I), ("high_bpm", I), ("seconds", I),
    ), ("activity_id", "zone")),
    "garmin_activity_laps": ((
        ("activity_id", I), ("lap", I), ("start_s", N), ("duration_s", N), ("distance_m", N), ("avg_hr", N),
        ("max_hr", N), ("avg_speed_mps", N), ("max_speed_mps", N), ("avg_power", N), ("max_power", N),
        ("normalized_power", N), ("avg_cadence", N), ("ascent_m", N), ("descent_m", N), ("calories", N),
        ("type", T),
    ), ("activity_id", "lap")),
}
HEADLINE = "garmin_activities"
SAMPLES = "garmin_activity_samples"
ZONES = "garmin_activity_hr_zones"
LAPS = "garmin_activity_laps"
SAMPLE_COLUMNS = tuple(c for c, _ in TABLES[SAMPLES][0])

FEEL = {0: "very weak", 25: "weak", 50: "normal", 75: "strong", 100: "very strong"}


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


def _display(key: Any) -> str | None:
    """Garmin's and the FIT's sport keys as names: trail_running -> Trail running."""
    t = _text(key, 60)
    if not t or t.lower() in ("generic", "all", "invalid", "uncategorized"):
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
    """The rows of the four tables for one activity. `read(name)` gives one of FILES (bytes, or
    None when it is missing or too large); `every_s` keeps one sample every so many seconds;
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
    samples, every_s = _thin(activity_id, full, t0, offset, every_s)

    zones, zones_source = _zones_from_garmin(activity_id, f.json("hr_zones"), account_zones, fit_sport, type_key)
    if not zones:
        zones = _zones_from_samples(activity_id, full, account_zones, fit_sport, type_key)
        zones_source = "computed" if zones else None

    laps, laps_source = _laps_from_splits(activity_id, _dict(f.json("splits")), t0)
    if not laps:
        laps = _laps_from_fit(activity_id, f.csv("laps.csv"), t0, foot)
        laps_source = "fit" if laps else None

    max_cadence = _first(_num(dto.get("maxRunCadence")), _num(dto.get("maxBikeCadence")))
    if max_cadence is None and _num(session.get("max_cadence")) is not None:
        max_cadence = _num(session.get("max_cadence")) * (2 if foot else 1)
    feel = _int(dto.get("directWorkoutFeel"))
    rpe = _in(dto.get("directWorkoutRpe"), 1, 100)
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
        "samples": len(samples),
        "samples_every_s": every_s if samples else None,
        "samples_source": source if samples else None,
        "zones_source": zones_source,
        "laps_source": laps_source,
    }
    return {HEADLINE: [headline], SAMPLES: samples, ZONES: zones, LAPS: laps}


# ------------------------------------------------------------------ samples

# A full-resolution sample: (time as naive UTC, heart_rate, speed, cadence, power, altitude, distance, temperature)
Sample = tuple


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
                        _cell(r.get("distance")), _cell(r.get("temperature")))
        if any(v is not None for v in values):
            out.append((ts, *values))
    return _plausible(out, start), "fit"


def _metric_indexes(descriptors: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for d in _dicts(descriptors):
        idx, key = d.get("metricsIndex"), d.get("key")
        if isinstance(key, str) and isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < 256:
            out[key] = idx
    return out


def _samples_from_details(details: dict, start: datetime | None, foot: bool) -> tuple[list[Sample], str | None]:
    idx = _metric_indexes(details.get("metricDescriptors"))
    if not idx or ("directTimestamp" not in idx and not (start and "sumElapsedDuration" in idx)):
        return [], None
    order = ("directDoubleCadence", "directRunCadence", "directBikeCadence") if foot else \
        ("directBikeCadence", "directRunCadence")
    cadence_key = next((k for k in order if k in idx), None)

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
                        at(row, "directAirTemperature"))
        if any(v is not None for v in values):
            out.append((ts, *values))
    return _plausible(out, start), "garmin"


def _plausible(samples: list[Sample], start: datetime | None) -> list[Sample]:
    """In time order, without samples far from the activity (a broken clock: more than a day
    before its start or two days after it)."""
    samples.sort(key=lambda s: s[0])
    if start is not None:
        samples = [s for s in samples if start - timedelta(days=1) <= s[0] <= start + timedelta(days=2)]
    return samples


def _thin(activity_id: int, samples: list[Sample], t0: datetime | None, offset: timedelta,
          every_s: int) -> tuple[list[tuple], int]:
    """Rows of garmin_activity_samples, the first sample of each `every_s` seconds (more, for a
    file longer than MAX_SAMPLES of them), and the step kept."""
    if not samples or t0 is None:
        return [], every_s
    every = max(1, every_s)
    span = (samples[-1][0] - samples[0][0]).total_seconds()
    while span / every > MAX_SAMPLES:
        every *= 2
    out, last = [], None
    for ts, *values in samples:
        t = int(round((ts - t0).total_seconds()))
        bucket = t // every
        if bucket == last:
            continue
        last = bucket
        out.append((activity_id, t, (ts + offset).strftime("%Y-%m-%d %H:%M:%S"), *values))
    return out, every


# ------------------------------------------------------------------ heart-rate zones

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
    """Each zone's highest bpm: one below the next zone's floor; the last one's is the maximum."""
    highs = []
    for i, low in enumerate(lows):
        nxt = lows[i + 1] if i + 1 < len(lows) else None
        highs.append(nxt - 1 if nxt is not None and low is not None and nxt > low else
                     (top if i + 1 == len(lows) else None))
    return highs


def _zones_from_garmin(activity_id: int, data: Any, account_zones: Any, *sport_keys: Any) -> tuple[list[dict], str | None]:
    zones: dict[int, dict] = {}
    for z in _dicts(data):
        n = _int(z.get("zoneNumber"))
        if n is None or not 1 <= n <= 10 or n in zones:
            continue
        zones[n] = {"low": _int(_in(z.get("zoneLowBoundary"), 1, 300)), "secs": _in(z.get("secsInZone"), 0, 10**6)}
    if not zones:
        return [], None
    order = sorted(zones)
    lows = [zones[n]["low"] for n in order]
    acct = _account_floors(account_zones, *sport_keys)
    # The account's maximum closes the top zone only when its zones are the ones Garmin used here.
    top = acct[1] if acct and order == [1, 2, 3, 4, 5] and acct[0] == lows else None
    highs = _bounds(lows, top)
    return [{"activity_id": activity_id, "zone": n, "low_bpm": lows[i], "high_bpm": highs[i],
             "seconds": _int(zones[n]["secs"])} for i, n in enumerate(order)], "garmin"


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
        })
    return out
