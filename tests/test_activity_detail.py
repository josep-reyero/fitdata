"""Each activity's detail in the index (apps/fitdata_garmin/extract_activity.py): its headline, its
samples, its route, its time in heart-rate and power zones, its power curve, its laps, typed
splits and their totals, strength sets, weather, gear and personal records, from the FIT-derived
files or Garmin's, with the fallbacks, the gaps and the odd files an archive has; and how the index
keeps them up to date (only what changed is read again, a full rebuild makes the same rows,
removed files remove rows). Every value here is made up; every position lies in the open sea."""
from __future__ import annotations

import json
import logging
import random
import shutil
import sqlite3
from pathlib import Path

import pytest

from conftest import DAY
from fitdata_garmin import extract_activity as xa
from fitdata_garmin import index, paths

AID = 222
START_UTC = "2026-11-14 06:00:00"      # 07:00 local, one hour ahead of GMT
START_LOCAL = "2026-11-14 07:00:00"
FLOORS = [100, 120, 140, 160, 180]


SEMI = 2**31 / 180  # semicircles per degree


def _records(n: int = 120, hr: bool = True, foot: bool = True, start: str = "2026-11-14T06:00:00",
             dynamics: bool = False) -> str:
    """records.csv as fit.derive_activity writes it (the FIT's names and units): positions in
    semicircles at 0.1 N 0.1 E, running dynamics in ms, %, mm, %, mm."""
    head = "timestamp,position_lat,position_long,distance,enhanced_speed,enhanced_altitude," + \
        ("heart_rate," if hr else "") + "cadence,fractional_cadence,power,temperature" + \
        (",stance_time,stance_time_balance,vertical_oscillation,vertical_ratio,step_length" if dynamics else "")
    lines = [head]
    h, m = int(start[11:13]), int(start[14:16])
    for i in range(n):
        s = i % 60
        mm = m + i // 60
        ts = f"{start[:11]}{h + mm // 60:02d}:{mm % 60:02d}:{s:02d}+00:00"
        row = [ts, "1193046", "1193046", f"{i * 3.0:.1f}", "3.012", "101.25"] + ([str(110 + i // 4)] if hr else []) + \
            ["85" if foot else "90", "0.5" if foot else "", "" if foot else "210", "12"] + \
            (["251.3", "49.62", "88.4", "8.07", "1098.0"] if dynamics else [])
        lines.append(",".join(row))
    return "\n".join(lines) + "\n"


def _summary(**dto) -> dict:
    return {"activityId": AID, "activityTypeDTO": {"typeKey": "trail_running"},
            "summaryDTO": {"startTimeGMT": "2026-11-14T06:00:00.0", "startTimeLocal": "2026-11-14T07:00:00.0",
                           "maxSpeed": 4.2, "averageMovingSpeed": 3.1, "minHR": 95, "maxRunCadence": 182,
                           "minElevation": 98.0, "maxElevation": 140.5, "averageTemperature": 12.0,
                           "aerobicTrainingEffectMessage": "IMPROVING_AEROBIC_BASE_8", "directWorkoutFeel": 75,
                           "directWorkoutRpe": 60, "steps": 600, "differenceBodyBattery": -9,
                           "startLatitude": 0.01, "startLongitude": 0.01, **dto}}


def _zones(secs=(10, 20, 30, 40, 0)) -> list:
    return [{"zoneNumber": z + 1, "secsInZone": float(s), "zoneLowBoundary": FLOORS[z]} for z, s in enumerate(secs)]


def _splits() -> dict:
    return {"lapDTOs": [
        {"lapIndex": 1, "startTimeGMT": "2026-11-14T06:00:00.0", "duration": 60.0, "distance": 180.0, "averageHR": 115.5,
         "maxHR": 125, "averageSpeed": 3.0, "maxSpeed": 3.4, "averageRunCadence": 171.0, "elevationGain": 4.0,
         "elevationLoss": 1.0, "intensityType": "WARMUP", "startLatitude": 0.01},
        {"lapIndex": 2, "startTimeGMT": "2026-11-14T06:01:00.0", "duration": 60.0, "distance": 180.0,
         "averageHR": 130.0, "intensityType": "ACTIVE"}]}


def _account(sport: str = "DEFAULT", floors=FLOORS, top=195) -> list:
    return [{"trainingMethod": "HR_MAX", "sport": sport, "maxHeartRateUsed": top,
             **{f"zone{z + 1}Floor": f for z, f in enumerate(floors)}}]


FILE_NAMES = {"summary": "processed/summary.json", "details": "processed/details.json", "splits": "processed/splits.json",
              "hr_zones": "processed/hr_zones.json", "power_zones": "processed/power_zones.json",
              "typed_splits": "processed/typed_splits.json", "split_summaries": "processed/split_summaries.json",
              "exercise_sets": "processed/exercise_sets.json", "weather": "processed/weather.json",
              "gear": "processed/gear.json", "personal_records": "processed/personal_records.json",
              "records": "derived/records.csv", "laps": "derived/laps.csv", "session": "derived/session.json",
              "tiz": "derived/time_in_zone.json", "fit_splits": "derived/splits.json",
              "fit_split_summaries": "derived/split_summaries.json", "fit_sets": "derived/sets.json"}


def _power_zones() -> list:
    return [{"zoneNumber": z + 1, "secsInZone": float(s), "zoneLowBoundary": w}
            for z, (s, w) in enumerate(zip((5, 10, 60, 30, 15), (0, 150, 200, 240, 280)))]


def _tiz(hr=True, power=True, reference="session") -> list:
    """derived/time_in_zone.json: the FIT's messages as fit.derive_activity keeps them (a lap's, then
    the session's)."""
    msg = {"timestamp": "2026-11-14 06:02:00+00:00", "reference_mesg": reference, "reference_index": 0}
    if hr:
        msg |= {"time_in_hr_zone": [3.0, 11.0, 21.0, 31.0, 41.0, 1.0], "hr_zone_high_boundary": [99, 119, 139, 159, 179, 195]}
    if power:
        msg |= {"time_in_power_zone": [0.0, 6.0, 12.0, 61.0, 31.0, 10.0], "power_zone_high_boundary": [0, 149, 199, 239, 279, 65535]}
    return [{**msg, "reference_mesg": "lap", "time_in_hr_zone": [9.0] * 6}, msg]


def _typed_splits() -> dict:
    return {"activityId": AID, "splits": [
        {"type": "RWD_RUN", "startTimeGMT": "2026-11-14T06:00:00.0", "duration": 80.0, "movingDuration": 80.0,
         "distance": 240.0, "averageHR": 120.0, "maxHR": 130, "averageSpeed": 3.0, "elevationGain": 2.0,
         "startLatitude": 0.01},
        {"type": "RWD_WALK", "startTimeGMT": "2026-11-14T06:01:20.0", "duration": 40.0, "distance": 60.0,
         "averageSpeed": 1.5},
        {"distance": 5.0}]}  # no type: left out


def _split_summaries() -> dict:
    return {"activityId": AID, "splitSummaries": [
        {"splitType": "RWD_RUN", "noOfSplits": 1, "duration": 80.0, "distance": 240.0, "averageHR": 120.0},
        {"splitType": "RWD_WALK", "noOfSplits": 1, "duration": 40.0, "distance": 60.0},
        {"splitType": "RWD_WALK", "noOfSplits": 9}]}  # a type seen twice: the first one


def _exercise_sets() -> dict:
    return {"activityId": AID, "exerciseSets": [
        {"exercises": [{"probability": 40.0, "category": "SQUAT", "name": "AIR_SQUAT"},
                       {"probability": 95.5, "category": "BENCH_PRESS", "name": "BARBELL_BENCH_PRESS"}],
         "duration": 45.5, "repetitionCount": 10, "weight": 60000.0, "setType": "ACTIVE",
         "startTime": "2026-11-14T06:00:30.0", "messageIndex": 0},
        {"exercises": [], "duration": 90.0, "repetitionCount": None, "weight": None, "setType": "REST",
         "startTime": "2026-11-14T06:01:15.5", "messageIndex": 1},
        {"exercises": [{"probability": 99.0, "category": "PLANK", "name": None}], "duration": 60.0,
         "repetitionCount": None, "weight": -1, "setType": "ACTIVE", "startTime": "2026-11-14T06:02:45.5"}]}


def _fit_sets() -> list:
    return [{"timestamp": "2026-11-14 06:01:15+00:00", "duration": 45.0, "repetitions": 8, "weight": 22.5,
             "set_type": "active", "start_time": "2026-11-14 06:00:30+00:00", "category": ["squat"],
             "category_subtype": [37], "message_index": 0},
            {"timestamp": "2026-11-14 06:02:45+00:00", "duration": 90.0, "set_type": "rest",
             "start_time": "2026-11-14 06:01:15+00:00", "message_index": 1}]


def _weather() -> dict:
    return {"issueDate": "2026-11-14T06:00:00.000+0000", "temp": 50, "apparentTemp": 46, "dewPoint": 41,
            "relativeHumidity": 71, "windDirection": 225, "windDirectionCompassPoint": "sw", "windSpeed": 10,
            "windGust": None, "latitude": 0.01, "longitude": 0.01,
            "weatherTypeDTO": {"weatherTypeId": None, "desc": "Mostly Cloudy", "image": None}}


def _gear() -> list:
    return [{"gearPk": 1, "uuid": "00000000-0000-4000-8000-0000000000aa", "gearMakeName": "Madeup",
             "gearModelName": "Road 3", "gearTypeName": "Shoes", "gearStatusName": "active",
             "displayName": "Invented trainers", "customMakeModel": "", "dateBegin": "2026-09-01T00:00:00.0",
             "maximumMeters": 800000.0},
            {"uuid": "00000000-0000-4000-8000-0000000000bb", "gearMakeName": "Madeup", "gearModelName": "Pod",
             "gearTypeName": "Other", "gearStatusName": "retired", "maximumMeters": 0.0}]


def _personal_records() -> list:
    ms0 = 1794636000000  # 2026-11-14 06:00:00 GMT
    return [{"typeId": 3, "activityId": AID, "value": 1499.5, "prStartTimeGmt": ms0 + 30_000},
            {"typeId": 42, "activityId": AID, "value": 7.0},
            {"typeId": 1, "activityId": 999, "value": 250.0}]  # another activity's: left out


def _extra_files() -> dict:
    """Every file beyond summary, splits, zones and records, with made-up contents."""
    return {"power_zones": _power_zones(), "typed_splits": _typed_splits(), "split_summaries": _split_summaries(),
            "exercise_sets": _exercise_sets(), "weather": _weather(), "gear": _gear(),
            "personal_records": _personal_records(), "tiz": _tiz()}


def _files(**kw) -> dict[str, bytes]:
    out = {}
    for name, data in kw.items():
        rel = FILE_NAMES[name]
        out[rel] = data.encode() if isinstance(data, str) else json.dumps(data).encode()
    return out


def _extract(files: dict[str, bytes], every: int = 1, zones=None, manifest=None) -> dict[str, list]:
    m = manifest if manifest is not None else {"id": AID, "type": "trail_running", "start_utc": START_UTC,
                                                "start_local": START_LOCAL}
    return xa.activity(AID, m, files.get, every, zones)


# ------------------------------------------------------------------ extraction


def test_samples_come_from_the_fit_records_in_plain_units():
    got = _extract(_files(records=_records(), summary=_summary()))
    rows = got[xa.SAMPLES]
    assert len(rows) == 120 and xa.SAMPLE_COLUMNS == (
        "activity_id", "t", "at", "heart_rate", "speed_mps", "cadence", "power_w", "altitude_m", "distance_m",
        "temperature_c", "ground_contact_ms", "ground_contact_balance_left_pct", "vertical_oscillation_cm",
        "vertical_ratio_pct", "stride_length_m")
    first = dict(zip(xa.SAMPLE_COLUMNS, rows[0]))
    # Local time from the activity's own offset; cadence in steps per minute on foot (85.5 strides x 2).
    assert first == {"activity_id": AID, "t": 0, "at": "2026-11-14 07:00:00", "heart_rate": 110, "speed_mps": 3.012,
                     "cadence": 171, "power_w": None, "altitude_m": 101.2, "distance_m": 0, "temperature_c": 12,
                     "ground_contact_ms": None, "ground_contact_balance_left_pct": None,
                     "vertical_oscillation_cm": None, "vertical_ratio_pct": None, "stride_length_m": None}
    assert dict(zip(xa.SAMPLE_COLUMNS, rows[-1]))["t"] == 119
    head = got[xa.HEADLINE][0]
    assert (head["samples"], head["samples_every_s"], head["samples_source"]) == (120, 1, "fit")


def test_a_ride_keeps_power_and_revolutions_per_minute():
    rows = _extract(_files(records=_records(foot=False)), manifest={"id": AID, "type": "road_biking",
                                                                    "start_utc": START_UTC, "start_local": START_LOCAL})
    first = dict(zip(xa.SAMPLE_COLUMNS, rows[xa.SAMPLES][0]))
    assert (first["cadence"], first["power_w"]) == (90, 210)


def test_older_activities_keep_one_sample_every_ten_seconds():
    rows = _extract(_files(records=_records()), every=xa.THINNED_EVERY_S)[xa.SAMPLES]
    assert [r[1] for r in rows] == list(range(0, 120, 10))
    assert _extract(_files(records=_records()), every=10)[xa.HEADLINE][0]["samples_every_s"] == 10


def test_without_a_fit_the_samples_come_from_garmins_details():
    keys = ["directTimestamp", "sumElapsedDuration", "directHeartRate", "directSpeed", "directElevation", "sumDistance",
            "directDoubleCadence", "directLatitude", "directLongitude", "directPower", "directAirTemperature"]
    ms0 = 1794636000000  # 2026-11-14 06:00:00 GMT
    details = {"metricDescriptors": [{"metricsIndex": i, "key": k} for i, k in enumerate(keys)],
               "activityDetailMetrics": [{"metrics": [ms0 + i * 5000, i * 5.0, 120 + i, 2.5, 50.0, i * 12.5, 168.0,
                                                      0.01, 0.01, None, 8.0]} for i in range(10)]
               + [{"metrics": "junk"}, {"metrics": [None] * 11}]}
    got = _extract(_files(details=details, records="timestamp,heart_rate\n"))
    rows = [dict(zip(xa.SAMPLE_COLUMNS, r)) for r in got[xa.SAMPLES]]
    assert [r["t"] for r in rows] == list(range(0, 50, 5)) and rows[1]["at"] == "2026-11-14 07:00:05"
    assert rows[1] == {"activity_id": AID, "t": 5, "at": "2026-11-14 07:00:05", "heart_rate": 121, "speed_mps": 2.5,
                       "cadence": 168, "power_w": None, "altitude_m": 50, "distance_m": 12, "temperature_c": 8,
                       "ground_contact_ms": None, "ground_contact_balance_left_pct": None,
                       "vertical_oscillation_cm": None, "vertical_ratio_pct": None, "stride_length_m": None}
    assert got[xa.HEADLINE][0]["samples_source"] == "garmin"
    # Garmin's chart series gives positions in degrees: the route, at the samples' seconds.
    assert got[xa.TRACK][:2] == [(AID, 0, 0.01, 0.01), (AID, 5, 0.01, 0.01)]
    assert got[xa.HEADLINE][0]["track_source"] == "garmin" and got[xa.HEADLINE][0]["track_points"] == 10


def test_time_in_zones_is_garmins_with_its_bounds():
    got = _extract(_files(records=_records(), hr_zones=_zones()))
    zones = got[xa.ZONES]
    assert [(z["zone"], z["low_bpm"], z["high_bpm"], z["seconds"]) for z in zones] == [
        (1, 100, 119, 10), (2, 120, 139, 20), (3, 140, 159, 30), (4, 160, 179, 40), (5, 180, None, 0)]
    assert got[xa.HEADLINE][0]["zones_source"] == "garmin"
    # The account's maximum closes zone 5 only when its zones are the ones Garmin used.
    assert _extract(_files(hr_zones=_zones()), zones=_account())[xa.ZONES][-1]["high_bpm"] == 195
    assert _extract(_files(hr_zones=_zones()), zones=_account(floors=[90, 110, 130, 150, 170]))[xa.ZONES][-1]["high_bpm"] is None


def test_without_garmins_zones_they_are_worked_out_from_the_samples_and_the_accounts_zones():
    got = _extract(_files(records=_records()), zones=_account("RUNNING") + _account("CYCLING", [1, 2, 3, 4, 5], 9))
    # Heart rate 110 to 139, one second each: 40 s below 120 (zone 1), 80 s in zone 2.
    assert [(z["zone"], z["low_bpm"], z["high_bpm"], z["seconds"]) for z in got[xa.ZONES]] == [
        (1, 100, 119, 40), (2, 120, 139, 80), (3, 140, 159, 0), (4, 160, 179, 0), (5, 180, 195, 0)]
    assert got[xa.HEADLINE][0]["zones_source"] == "computed"


def test_zones_are_never_guessed():
    assert _extract(_files(records=_records()))[xa.ZONES] == []                                 # no account zones
    assert _extract(_files(records=_records(hr=False)), zones=_account())[xa.ZONES] == []        # no heart rate
    assert _extract(_files(records=_records()), zones=_account(floors=[100, 90, 140, 160, 180]))[xa.ZONES] == []
    assert _extract(_files(records=_records()), zones={"nonsense": True})[xa.ZONES] == []
    assert _extract(_files(records=_records(), hr_zones=[]), zones=None)[xa.HEADLINE][0]["zones_source"] is None


def test_laps_come_from_garmins_splits_with_their_type():
    laps = _extract(_files(splits=_splits(), laps="start_time,total_timer_time\n"))[xa.LAPS]
    assert [(lap["lap"], lap["start_s"], lap["duration_s"], lap["avg_hr"], lap["avg_cadence"], lap["type"]) for lap in laps] == [
        (1, 0, 60.0, 115.5, 171.0, "warmup"), (2, 60, 60.0, 130.0, None, "active")]
    assert "startLatitude" not in json.dumps(laps)


def test_without_splits_the_laps_come_from_the_fit():
    laps_csv = ("start_time,total_timer_time,total_elapsed_time,total_distance,avg_heart_rate,max_heart_rate,"
                "enhanced_avg_speed,avg_cadence,avg_fractional_cadence,total_ascent,total_descent,intensity\n"
                "2026-11-14T06:00:00+00:00,600.5,610,1800.2,140,151,3.0,84,0.5,12,3,active\n"
                "2026-11-14T06:10:10+00:00,300,300,,,,,,,,,rest\n")
    got = _extract(_files(laps=laps_csv))
    assert [(lap["lap"], lap["start_s"], lap["duration_s"], lap["distance_m"], lap["avg_cadence"], lap["type"])
            for lap in got[xa.LAPS]] == [(1, 0, 600.5, 1800.2, 169, "active"), (2, 610, 300, None, None, "rest")]
    assert got[xa.HEADLINE][0]["laps_source"] == "fit"


def test_the_headline_has_what_garmin_gives_and_falls_back_to_the_fit():
    session = [{"sport": "running", "sub_sport": "trail", "max_speed": 5.0, "max_power": 400, "max_cadence": 92}]
    head = _extract(_files(summary=_summary(), session=session))[xa.HEADLINE][0]
    assert {k: head[k] for k in ("sport", "sub_sport", "type_name", "max_speed_mps", "min_hr", "max_cadence",
                                 "max_power", "aerobic_te_message", "feel", "feel_label", "perceived_effort",
                                 "body_battery_change")} == {
        "sport": "Running", "sub_sport": "Trail", "type_name": "Trail running", "max_speed_mps": 4.2, "min_hr": 95,
        "max_cadence": 182, "max_power": 400, "aerobic_te_message": "IMPROVING_AEROBIC_BASE", "feel": 75,
        "feel_label": "strong", "perceived_effort": 6, "body_battery_change": -9}
    only_fit = _extract(_files(summary="not json {", session=session))[xa.HEADLINE][0]
    assert (only_fit["max_speed_mps"], only_fit["max_cadence"], only_fit["min_hr"]) == (5.0, 184, None)
    assert set(xa.columns(xa.HEADLINE)) == set(head) | {"files_digest"}


def test_positions_are_only_in_the_track_and_the_headlines_route():
    """A dashboard or an export that leaves the route out leaves out garmin_activity_track and the
    start_, end_, min_ and max_ lat/lon columns of garmin_activities; nothing else holds a position."""
    for name in xa.TABLES:
        found = [c for c in xa.columns(name) if c.split("_")[-1] in ("lat", "lon", "long", "latitude", "longitude",
                                                                    "polyline") or "position" in c]
        assert found == {xa.TRACK: ["lat", "lon"],
                         xa.HEADLINE: ["start_lat", "start_lon", "end_lat", "end_lon", "min_lat", "max_lat", "min_lon",
                                       "max_lon"]}.get(name, []), name


def test_an_activity_without_files_has_only_its_headline_row():
    got = _extract({})
    assert all(got[t] == [] for t in xa.TABLES if t != xa.HEADLINE)
    head = got[xa.HEADLINE][0]
    assert head["activity_id"] == AID and head["sport"] == "Trail running" and head["samples"] == 0
    assert head["samples_source"] is None and head["samples_every_s"] is None
    assert {k: v for k, v in head.items() if k.endswith(("_source", "_lat", "_lon", "_every_s")) or k.startswith("avg_")
            or k == "track_points"} == {
        **dict.fromkeys(("samples_source", "track_source", "zones_source", "power_zones_source", "laps_source",
                         "splits_source", "split_summaries_source", "sets_source", "samples_every_s", "track_every_s",
                         "start_lat", "start_lon", "end_lat", "end_lon", "min_lat", "max_lat", "min_lon", "max_lon",
                         "avg_moving_speed_mps", "avg_temperature_c", "avg_ground_contact_ms",
                         "avg_ground_contact_balance_left_pct", "avg_vertical_oscillation_cm",
                         "avg_vertical_ratio_pct", "avg_stride_length_m")), "track_points": 0}


def test_damaged_files_are_left_out_and_logged(caplog):
    caplog.set_level(logging.WARNING, "fitdata")
    got = _extract({"processed/summary.json": b"\xff\xfe{", "derived/records.csv": b"\x00\x00 not a csv \x00",
                    "processed/hr_zones.json": b"[" * 100_000, "processed/splits.json": b"{\"lapDTOs\": 5}"})
    assert got[xa.SAMPLES] == got[xa.ZONES] == got[xa.LAPS] == []
    assert "not JSON" in caplog.text


def _scramble(x, rng):
    odd = [None, "", "x", -1, 10**30, float("nan"), [], {}, True, "2026-13-45T99:99:99+00:00"]
    if isinstance(x, dict):
        return {k: _scramble(v, rng) for k, v in x.items() if rng.random() > 0.1}
    if isinstance(x, list):
        return [_scramble(v, rng) for v in x[: rng.randint(0, len(x))]]
    return rng.choice(odd) if rng.random() < 0.3 else x


def test_scrambled_files_never_raise():
    rng = random.Random(11)
    lines = _records(30).splitlines()
    for _ in range(200):
        records = "\n".join(lines[:1] + [",".join(rng.choice(["", "x", "-5", "1e400", c]) if rng.random() < 0.3 else c
                                                   for c in line.split(",")) for line in lines[1:]])
        files = _files(summary=_scramble(_summary(), rng), hr_zones=_scramble(_zones(), rng),
                       splits=_scramble(_splits(), rng), records=records,
                       **{k: _scramble(v, rng) for k, v in _extra_files().items()})
        got = _extract(files, zones=_scramble(_account(), rng))
        for r in got[xa.SAMPLES]:
            assert isinstance(r[1], int) and (r[3] is None or 1 <= r[3] <= 300)
        for r in got[xa.TRACK]:
            assert -90 <= r[2] <= 90 and -180 <= r[3] <= 180


# ------------------------------------------------------------------ running dynamics


def test_running_dynamics_come_from_the_fit_in_the_columns_units():
    got = _extract(_files(records=_records(dynamics=True)))
    first = dict(zip(xa.SAMPLE_COLUMNS, got[xa.SAMPLES][0]))
    # FIT profile: stance_time ms, stance_time_balance %, vertical_oscillation mm, vertical_ratio %, step_length mm.
    assert {k: first[k] for k in xa.SAMPLE_COLUMNS[10:]} == {
        "ground_contact_ms": 251, "ground_contact_balance_left_pct": 49.6, "vertical_oscillation_cm": 8.8,
        "vertical_ratio_pct": 8.1, "stride_length_m": 1.1}


def test_running_dynamics_from_garmins_chart_series_follow_its_units():
    keys = ["directTimestamp", "directGroundContactTime", "directGroundContactBalanceLeft", "directVerticalOscillation",
            "directVerticalRatio", "directStrideLength", "directPower"]
    ms0 = 1794636000000

    def details(units: dict) -> dict:
        return {"metricDescriptors": [{"metricsIndex": i, "key": k, **({"unit": {"key": units[k]}} if k in units else {})}
                                      for i, k in enumerate(keys)],
                "activityDetailMetrics": [{"metrics": [ms0, 248.0, 50.3, 8.84, 7.93, 110.4, 265.0]}]}
    row = dict(zip(xa.SAMPLE_COLUMNS, _extract(_files(details=details({})))[xa.SAMPLES][0]))
    # Without a unit, Garmin's centimetres; running power is power_w.
    assert {k: row[k] for k in xa.SAMPLE_COLUMNS[10:]} | {"power_w": row["power_w"]} == {
        "ground_contact_ms": 248, "ground_contact_balance_left_pct": 50.3, "vertical_oscillation_cm": 8.8,
        "vertical_ratio_pct": 7.9, "stride_length_m": 1.1, "power_w": 265}
    metres = details({"directStrideLength": "meter", "directVerticalOscillation": "millimeter"})
    metres["activityDetailMetrics"][0]["metrics"][3:6] = [88.4, 7.93, 1.104]
    row = dict(zip(xa.SAMPLE_COLUMNS, _extract(_files(details=metres))[xa.SAMPLES][0]))
    assert (row["vertical_oscillation_cm"], row["stride_length_m"]) == (8.8, 1.1)
    odd = dict(zip(xa.SAMPLE_COLUMNS, _extract(_files(details=details({"directStrideLength": "dimensionless"})))
                   [xa.SAMPLES][0]))
    assert odd["stride_length_m"] is None and odd["vertical_oscillation_cm"] == 8.8  # an unknown unit is not guessed


def test_laps_and_the_headline_have_running_dynamics_averages():
    splits = _splits()
    splits["lapDTOs"][0] |= {"groundContactTime": 250.4, "groundContactBalanceLeft": 49.71, "verticalOscillation": 8.84,
                             "verticalRatio": 7.93, "strideLength": 110.2}
    lap = _extract(_files(splits=splits))[xa.LAPS][0]
    assert {k: lap[k] for k in lap if k.startswith("avg_") and k[4:] in xa.SAMPLE_COLUMNS[10:]} == {
        "avg_ground_contact_ms": 250, "avg_ground_contact_balance_left_pct": 49.7, "avg_vertical_oscillation_cm": 8.8,
        "avg_vertical_ratio_pct": 7.9, "avg_stride_length_m": 1.1}
    laps_csv = ("start_time,total_timer_time,avg_stance_time,avg_stance_time_balance,avg_vertical_oscillation,"
                "avg_vertical_ratio,avg_step_length\n2026-11-14T06:00:00+00:00,600,248.0,50.2,90.0,8.6,1050.0\n")
    lap = _extract(_files(laps=laps_csv))[xa.LAPS][0]
    assert (lap["avg_ground_contact_ms"], lap["avg_vertical_oscillation_cm"], lap["avg_stride_length_m"]) == (248, 9, 1.05)
    head = _extract(_files(summary=_summary(groundContactTime=251.0, strideLength=104.0, verticalOscillation=9.1,
                                            verticalRatio=8.7, avgGroundContactBalance=49.9)))[xa.HEADLINE][0]
    assert (head["avg_ground_contact_ms"], head["avg_stride_length_m"], head["avg_ground_contact_balance_left_pct"]) == (
        251, 1.04, 49.9)
    session = [{"sport": "running", "avg_stance_time": 260.0, "avg_vertical_oscillation": 95.0, "avg_step_length": 990.0}]
    head = _extract(_files(session=session))[xa.HEADLINE][0]
    assert (head["avg_ground_contact_ms"], head["avg_vertical_oscillation_cm"], head["avg_stride_length_m"],
            head["avg_vertical_ratio_pct"]) == (260, 9.5, 0.99, None)
    # A ride has none.
    assert _extract(_files(records=_records(foot=False)))[xa.SAMPLES][0][10:] == (None,) * 5


# ------------------------------------------------------------------ the route


def _gps_records() -> str:
    """Five records: a fix, no fix, a fix at exactly 0, 0 (a watch without one), a fix, a fix."""
    rows = ["timestamp,position_lat,position_long,heart_rate"]
    for i, (lat, lon) in enumerate([(0.01, 0.02), (None, None), (0, 0), (0.0101, 0.0202), (0.0102, 0.0199)]):
        pos = f"{round(lat * SEMI)},{round(lon * SEMI)}" if lat is not None else ","
        rows.append(f"2026-11-14T06:00:0{i}+00:00,{pos},{120 + i}")
    return "\n".join(rows) + "\n"


def test_the_track_has_the_fits_positions_in_degrees_and_skips_samples_without_a_fix():
    got = _extract(_files(records=_gps_records()))
    assert got[xa.TRACK] == [(AID, 0, 0.01, 0.02), (AID, 3, 0.0101, 0.0202), (AID, 4, 0.0102, 0.0199)]
    assert len(got[xa.SAMPLES]) == 5  # every sample keeps its heart rate
    head = got[xa.HEADLINE][0]
    assert (head["track_points"], head["track_every_s"], head["track_source"]) == (3, 1, "fit")
    # Without Garmin's or the FIT's points, the start and end are the track's first and last fix; the box is the track's.
    assert {k: head[k] for k in ("start_lat", "start_lon", "end_lat", "end_lon", "min_lat", "max_lat", "min_lon", "max_lon")} == {
        "start_lat": 0.01, "start_lon": 0.02, "end_lat": 0.0102, "end_lon": 0.0199,
        "min_lat": 0.01, "max_lat": 0.0102, "min_lon": 0.0199, "max_lon": 0.0202}


def test_start_and_end_come_from_garmin_then_the_fit_session():
    head = _extract(_files(records=_gps_records(), summary=_summary(endLatitude=0.03, endLongitude=0.04)))[xa.HEADLINE][0]
    assert (head["start_lat"], head["start_lon"], head["end_lat"], head["end_lon"]) == (0.01, 0.01, 0.03, 0.04)
    session = [{"sport": "running", "start_position_lat": round(0.05 * SEMI), "start_position_long": round(0.06 * SEMI),
                "end_position_lat": round(0.07 * SEMI), "end_position_long": round(0.08 * SEMI),
                "nec_lat": round(0.09 * SEMI), "nec_long": round(0.1 * SEMI), "swc_lat": round(0.04 * SEMI),
                "swc_long": round(0.05 * SEMI)}]
    head = _extract(_files(session=session))[xa.HEADLINE][0]  # no samples: the session's corners make the box
    assert {k: head[k] for k in ("start_lat", "start_lon", "end_lat", "end_lon", "min_lat", "max_lat", "min_lon", "max_lon")} == {
        "start_lat": 0.05, "start_lon": 0.06, "end_lat": 0.07, "end_lon": 0.08,
        "min_lat": 0.04, "max_lat": 0.09, "min_lon": 0.05, "max_lon": 0.1}
    assert _extract(_files(session=[{"sport": "running", "start_position_lat": 10**12}]))[xa.HEADLINE][0]["start_lat"] is None


def test_without_positions_in_the_samples_the_track_comes_from_garmins_polyline():
    ms0 = 1794636000000
    details = {"geoPolylineDTO": {"polyline": [{"lat": 0.01, "lon": 0.02, "time": ms0}, {"lat": 0.011, "lon": 0.021, "time": ms0 + 4000},
                                               {"lat": 95.0, "lon": 0.0, "time": ms0 + 5000}, {"lat": 0.012, "lon": 0.022}]}}
    got = _extract(_files(records="timestamp,heart_rate\n2026-11-14T06:00:00+00:00,120\n", details=details))
    assert got[xa.TRACK] == [(AID, 0, 0.01, 0.02), (AID, 4, 0.011, 0.021)]
    assert got[xa.HEADLINE][0]["track_source"] == "polyline" and got[xa.HEADLINE][0]["samples_source"] == "fit"


def test_an_indoor_workout_has_no_route():
    got = _extract(_files(records="timestamp,heart_rate,power\n2026-11-14T06:00:00+00:00,120,200\n"))
    head = got[xa.HEADLINE][0]
    assert got[xa.TRACK] == [] and head["track_points"] == 0 and head["track_source"] is None
    assert head["start_lat"] is head["min_lat"] is None


# ------------------------------------------------------------------ zones and the power curve


def test_power_zones_are_garmins_with_their_bounds_else_the_fits():
    got = _extract(_files(power_zones=_power_zones(), tiz=_tiz()))
    assert [(z["zone"], z["low_w"], z["high_w"], z["seconds"]) for z in got[xa.POWER_ZONES]] == [
        (1, 0, 149, 5), (2, 150, 199, 10), (3, 200, 239, 60), (4, 240, 279, 30), (5, 280, None, 15)]
    assert got[xa.HEADLINE][0]["power_zones_source"] == "garmin"
    got = _extract(_files(tiz=_tiz()))
    # The FIT's first value is the time below zone 1; each boundary is the top of its zone; 65535 is no bound.
    assert [(z["zone"], z["low_w"], z["high_w"], z["seconds"]) for z in got[xa.POWER_ZONES]] == [
        (1, 1, 149, 6), (2, 150, 199, 12), (3, 200, 239, 61), (4, 240, 279, 31), (5, 280, None, 10)]
    assert got[xa.HEADLINE][0]["power_zones_source"] == "fit"
    none = _extract(_files(tiz=_tiz(power=False), power_zones=[]))
    assert none[xa.POWER_ZONES] == [] and none[xa.HEADLINE][0]["power_zones_source"] is None
    zero = _tiz()
    zero[1]["time_in_power_zone"] = [0.0] * 6  # bounds but no time: a workout without power
    assert _extract(_files(tiz=zero))[xa.POWER_ZONES] == []


def test_heart_rate_zones_fall_back_to_the_fits_time_in_zone_before_working_them_out():
    got = _extract(_files(records=_records(), tiz=_tiz()), zones=_account())
    assert [(z["zone"], z["low_bpm"], z["high_bpm"], z["seconds"]) for z in got[xa.ZONES]] == [
        (1, 100, 119, 11), (2, 120, 139, 21), (3, 140, 159, 31), (4, 160, 179, 41), (5, 180, 195, 1)]
    assert got[xa.HEADLINE][0]["zones_source"] == "fit"
    assert _extract(_files(records=_records(), tiz=_tiz(), hr_zones=_zones()))[xa.HEADLINE][0]["zones_source"] == "garmin"
    assert _extract(_files(records=_records(), tiz=_tiz(hr=False)), zones=_account())[xa.HEADLINE][0]["zones_source"] == "computed"
    # Only the session's message counts: a lap's alone is not the workout's time in zones.
    assert _extract(_files(tiz=_tiz()[:1]))[xa.ZONES] == []


def _power_records(seconds: int = 120) -> str:
    """A ride: 100 W, then 300 W from the 60th second for 30 s, then 100 W."""
    rows = ["timestamp,power"]
    for i in range(seconds):
        rows.append(f"2026-11-14T06:{i // 60:02d}:{i % 60:02d}+00:00,{300 if 60 <= i < 90 else 100}")
    return "\n".join(rows) + "\n"


def test_the_power_curve_is_the_best_average_for_each_duration_the_power_covers():
    got = _extract(_files(records=_power_records()))
    assert [(c["duration_s"], c["power_w"], c["start_s"]) for c in got[xa.POWER_CURVE]] == [
        (1, 300, 60), (5, 300, 60), (10, 300, 60), (15, 300, 60), (30, 300, 60), (60, 200, 30), (120, 150, 0)]
    # Worked out from every sample, so an older activity whose samples are thinned has the same curve.
    assert _extract(_files(records=_power_records()), every=10)[xa.POWER_CURVE] == got[xa.POWER_CURVE]
    assert _extract(_files(records=_power_records(59)))[xa.POWER_CURVE] == []          # under a minute of power
    assert _extract(_files(records=_records()))[xa.POWER_CURVE] == []                  # no power at all


def test_a_pause_counts_for_at_most_ten_seconds_in_the_power_curve():
    rows = ["timestamp,power"] + [f"2026-11-14T06:00:{i:02d}+00:00,200" for i in range(30)] + \
        [f"2026-11-14T06:10:{i:02d}+00:00,200" for i in range(30)]
    curve = _extract(_files(records="\n".join(rows) + "\n"))[xa.POWER_CURVE]
    assert curve[-1]["duration_s"] == 60 and curve[-1]["power_w"] == 200  # 29 + 10 + 30 = 69 seconds of power


# ------------------------------------------------------------------ typed splits, sets, weather, gear, records


def test_typed_splits_and_their_totals_are_garmins_else_the_fits():
    got = _extract(_files(typed_splits=_typed_splits(), split_summaries=_split_summaries()))
    assert [(s["split"], s["type"], s["kind"], s["start_s"], s["duration_s"], s["distance_m"], s["avg_hr"],
             s["avg_speed_mps"], s["ascent_m"]) for s in got[xa.SPLITS]] == [
        (1, "rwd_run", "run", 0, 80.0, 240.0, 120.0, 3.0, 2.0), (2, "rwd_walk", "walk", 80, 40.0, 60.0, None, 1.5, None)]
    assert "startLatitude" not in json.dumps(got[xa.SPLITS])
    assert [(s["type"], s["kind"], s["splits"], s["duration_s"], s["distance_m"]) for s in got[xa.SPLIT_SUMMARIES]] == [
        ("rwd_run", "run", 1, 80.0, 240.0), ("rwd_walk", "walk", 1, 40.0, 60.0)]
    head = got[xa.HEADLINE][0]
    assert (head["splits_source"], head["split_summaries_source"]) == ("garmin", "garmin")
    # The totals Garmin also gives inside summary.json.
    summary = _summary() | {"splitSummaries": _split_summaries()["splitSummaries"]}
    assert len(_extract(_files(summary=summary))[xa.SPLIT_SUMMARIES]) == 2
    fit_splits = [{"message_index": 1, "split_type": "interval_rest", "start_time": "2026-11-14 06:05:00+00:00",
                   "total_timer_time": 60.0},
                  {"message_index": 0, "split_type": "interval_warmup", "start_time": "2026-11-14 06:00:00+00:00",
                   "total_timer_time": 300.0, "total_distance": 800.0, "avg_heart_rate": 120}]
    fit_sums = [{"split_type": "climb_active", "num_splits": 3, "total_timer_time": 900.0, "total_ascent": 120}]
    got = _extract(_files(fit_splits=fit_splits, fit_split_summaries=fit_sums))
    assert [(s["split"], s["type"], s["kind"], s["start_s"], s["duration_s"], s["avg_hr"]) for s in got[xa.SPLITS]] == [
        (1, "interval_warmup", "warmup", 0, 300.0, 120), (2, "interval_rest", "rest", 300, 60.0, None)]
    assert [(s["type"], s["kind"], s["splits"], s["ascent_m"]) for s in got[xa.SPLIT_SUMMARIES]] == [
        ("climb_active", "climb", 3, 120)]
    assert (got[xa.HEADLINE][0]["splits_source"], got[xa.HEADLINE][0]["split_summaries_source"]) == ("fit", "fit")
    assert [xa._split_kind(k) for k in ("RWD_STAND", "INTERVAL_COOLDOWN", "CLIMB_REST", "SKI_RUN_SPLIT", "run_active")] == [
        "stand", "cooldown", "climb rest", "ski run", "run"]


def test_strength_sets_are_garmins_else_the_fits():
    got = _extract(_files(exercise_sets=_exercise_sets()))
    assert [{k: s[k] for k in xa.columns(xa.SETS)} for s in got[xa.SETS]] == [
        {"activity_id": AID, "set_number": 1, "type": "active", "category": "Bench press",
         "exercise": "Barbell bench press", "reps": 10, "weight_kg": 60, "duration_s": 45.5, "rest_s": 90, "start_s": 30},
        {"activity_id": AID, "set_number": 2, "type": "rest", "category": None, "exercise": None, "reps": None,
         "weight_kg": None, "duration_s": 90, "rest_s": None, "start_s": 75.5},
        {"activity_id": AID, "set_number": 3, "type": "active", "category": "Plank", "exercise": None, "reps": None,
         "weight_kg": None, "duration_s": 60, "rest_s": None, "start_s": 165.5}]
    assert got[xa.HEADLINE][0]["sets_source"] == "garmin"
    got = _extract(_files(fit_sets=_fit_sets(), exercise_sets={"activityId": AID, "exerciseSets": None}))
    # The FIT's exercise name comes from its profile (squat_exercise_name 37).
    assert [(s["set_number"], s["type"], s["category"], s["exercise"], s["reps"], s["weight_kg"], s["rest_s"], s["start_s"])
            for s in got[xa.SETS]] == [(1, "active", "Squat", "Goblet squat", 8, 22.5, 90, 30),
                                       (2, "rest", None, None, None, None, None, 75)]
    assert got[xa.HEADLINE][0]["sets_source"] == "fit"
    assert _extract(_files(records=_records()))[xa.HEADLINE][0]["sets_source"] is None


def test_the_weather_is_in_celsius_and_kmh():
    got = _extract(_files(weather=_weather(), summary=_summary()))[xa.WEATHER]
    assert got == [{"activity_id": AID, "issued_at": "2026-11-14 07:00", "temperature_c": 10, "feels_like_c": 7.8,
                    "dew_point_c": 5, "humidity_pct": 71, "wind_speed_kmh": 16.1, "wind_gust_kmh": None,
                    "wind_direction_deg": 225, "wind_direction": "SW", "condition": "Mostly Cloudy"}]
    assert "latitude" not in json.dumps(got)
    assert _extract(_files(weather={}))[xa.WEATHER] == []
    assert _extract(_files(weather={"issueDate": "2026-11-14T06:00:00.000+0000", "temp": "warm"}))[xa.WEATHER] == []


def test_gear_is_listed_as_garmin_names_it():
    got = _extract(_files(gear=_gear()))[xa.GEAR]
    assert [{k: g[k] for k in xa.columns(xa.GEAR)} for g in got] == [
        {"activity_id": AID, "n": 1, "gear_uuid": "00000000-0000-4000-8000-0000000000aa", "name": "Invented trainers",
         "make": "Madeup", "model": "Road 3", "type": "Shoes", "status": "active", "in_use_since": "2026-09-01",
         "max_distance_m": 800000.0},
        {"activity_id": AID, "n": 2, "gear_uuid": "00000000-0000-4000-8000-0000000000bb", "name": "Madeup Pod",
         "make": "Madeup", "model": "Pod", "type": "Other", "status": "retired", "in_use_since": None,
         "max_distance_m": None}]
    assert _extract(_files(gear=[]))[xa.GEAR] == []


def test_personal_records_have_a_name_and_unit_only_when_known():
    got = _extract(_files(personal_records=_personal_records()))[xa.RECORDS]
    assert [{k: r[k] for k in xa.columns(xa.RECORDS)} for r in got] == [
        {"activity_id": AID, "type_id": 3, "record": "5 km", "value": 1499.5, "unit": "s", "start_s": 30},
        {"activity_id": AID, "type_id": 42, "record": None, "value": 7.0, "unit": None, "start_s": None}]
    assert _extract(_files(personal_records=[]))[xa.RECORDS] == []


# ------------------------------------------------------------------ from a real FIT file


def _fit_file() -> bytes:
    """A FIT activity made with Garmin's own SDK: records with positions and running dynamics, the
    time in zones of a lap and of the session, two strength sets, a typed split and its total."""
    from datetime import datetime, timedelta, timezone

    from garmin_fit_sdk import Encoder, Profile
    m, t0 = Profile["mesg_num"], datetime(2026, 11, 14, 6, 0, 0, tzinfo=timezone.utc)
    e = Encoder()
    e.on_mesg(m["FILE_ID"], {"type": "activity", "manufacturer": "development", "time_created": t0})
    for i in range(70):
        e.on_mesg(m["RECORD"], {"timestamp": t0 + timedelta(seconds=i), "heart_rate": 130, "power": 250 + (i >= 40) * 50,
                                "position_lat": round(0.01 * SEMI) + i, "position_long": round(0.02 * SEMI),
                                "stance_time": 251.3, "stance_time_balance": 49.8, "vertical_oscillation": 89.4,
                                "vertical_ratio": 7.9, "step_length": 1123.0})
    zone = {"timestamp": t0, "reference_index": 0, "time_in_hr_zone": [0.0, 10.0, 60.0, 0.0, 0.0, 0.0],
            "hr_zone_high_boundary": [99, 119, 139, 159, 179, 195]}
    e.on_mesg(m["TIME_IN_ZONE"], {**zone, "reference_mesg": "lap"})
    e.on_mesg(m["TIME_IN_ZONE"], {**zone, "reference_mesg": "session"})
    e.on_mesg(m["SET"], {"timestamp": t0, "duration": 30.0, "repetitions": 12, "weight": 20.0, "set_type": "active",
                         "start_time": t0, "category": ["squat"], "category_subtype": [37], "message_index": 0})
    e.on_mesg(m["SET"], {"timestamp": t0, "duration": 40.0, "set_type": "rest", "start_time": t0 + timedelta(seconds=30),
                         "message_index": 1})
    e.on_mesg(m["SPLIT"], {"message_index": 0, "split_type": "rwd_run", "start_time": t0, "total_timer_time": 70.0,
                           "total_distance": 210.0})
    e.on_mesg(m["SPLIT_SUMMARY"], {"message_index": 0, "split_type": "rwd_run", "num_splits": 1, "total_timer_time": 70.0})
    e.on_mesg(m["SESSION"], {"timestamp": t0, "start_time": t0, "sport": "running", "avg_stance_time": 250.0})
    return e.close()


class _Store:
    """Just enough of an archive for fit.derive_activity: written files by key."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def write(self, key: str, data: bytes) -> int:
        self.files[key] = data
        return len(data)


def test_the_fit_file_gives_every_fallback_through_its_derived_files():
    from fitdata_garmin import fit
    store = _Store()
    info = fit.derive_activity(_fit_file(), store, "d")
    assert info["version"] == fit.DERIVE_VERSION and info["records"] == 70
    assert sorted(store.files) == ["d/records.csv", "d/session.json", "d/sets.json", "d/split_summaries.json",
                                   "d/splits.json", "d/time_in_zone.json"]
    got = _extract({f"derived/{k[2:]}": v for k, v in store.files.items()})
    first = dict(zip(xa.SAMPLE_COLUMNS, got[xa.SAMPLES][0]))
    assert {k: first[k] for k in xa.SAMPLE_COLUMNS[10:]} == {
        "ground_contact_ms": 251, "ground_contact_balance_left_pct": 49.8, "vertical_oscillation_cm": 8.9,
        "vertical_ratio_pct": 7.9, "stride_length_m": 1.12}
    assert got[xa.TRACK][0] == (AID, 0, 0.01, 0.02) and len(got[xa.TRACK]) == 70
    assert [(z["zone"], z["low_bpm"], z["high_bpm"], z["seconds"]) for z in got[xa.ZONES]][:2] == [(1, 100, 119, 10),
                                                                                               (2, 120, 139, 60)]
    assert [(s["category"], s["exercise"], s["reps"], s["weight_kg"], s["rest_s"]) for s in got[xa.SETS]] == [
        ("Squat", "Goblet squat", 12, 20, 40), (None, None, None, None, None)]
    assert [(s["kind"], s["duration_s"], s["distance_m"]) for s in got[xa.SPLITS]] == [("run", 70, 210)]
    assert [(s["kind"], s["splits"]) for s in got[xa.SPLIT_SUMMARIES]] == [("run", 1)]
    assert [(c["duration_s"], c["power_w"]) for c in got[xa.POWER_CURVE]] == [
        (1, 300), (5, 300), (10, 300), (15, 300), (30, 300), (60, 275)]
    head = got[xa.HEADLINE][0]
    assert (head["zones_source"], head["sets_source"], head["splits_source"], head["avg_ground_contact_ms"]) == (
        "fit", "fit", "fit", 250)


# ------------------------------------------------------------------ through the index


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data if isinstance(data, bytes) else (data if isinstance(data, str) else json.dumps(data)).encode())


def _activity(root: Path, aid: int, date: str = DAY, kind: str = "trail_running", records: str | None = None,
              fetched: str = "2026-11-14T08:00:00+01:00", **files) -> Path:
    ddir = root / "garmin" / "days" / date[:4] / date
    if not (ddir / "day.json").exists():
        _write(ddir / "day.json", {"date": date, "has_data": True, "headline": {}})
    adir = ddir / "activities" / f"0700-{kind}-{aid}"
    _write(adir / "activity.json", {"id": aid, "date": date, "type": kind, "start_local": f"{date} 07:00:00",
                                    "start_utc": f"{date} 06:00:00", "fetched_at": fetched})
    _write(adir / "derived" / "records.csv", records or _records(start=f"{date}T06:00:00"))
    for rel, data in _files(**files).items():
        _write(adir / rel, data)
    return adir


def _db_rows(sql: str):
    with sqlite3.connect(paths.DB) as db:
        return db.execute(sql).fetchall()


def _tables() -> dict[str, list]:
    return {t: _db_rows(f'SELECT * FROM "{t}" ORDER BY 1, 2') for t in xa.TABLES}


@pytest.fixture
def counted(monkeypatch):
    """How many activities the index reads again."""
    seen = []
    real = xa.activity

    def activity(activity_id, *a, **k):
        seen.append(activity_id)
        return real(activity_id, *a, **k)
    monkeypatch.setattr(xa, "activity", activity)
    return seen


def test_the_index_keeps_each_activitys_detail(archive):
    _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits())
    index.rebuild()
    assert _db_rows(f"SELECT count(*), min(t), max(t) FROM garmin_activity_samples WHERE activity_id = {AID}") == [(120, 0, 119)]
    assert _db_rows(f"SELECT zone, seconds FROM garmin_activity_hr_zones WHERE activity_id = {AID}") == [
        (1, 10), (2, 20), (3, 30), (4, 40), (5, 0)]
    assert _db_rows(f"SELECT lap, type FROM garmin_activity_laps WHERE activity_id = {AID}") == [(1, "warmup"), (2, "active")]
    # Every activity has its row, also one whose files hold no detail (conftest's 111).
    assert _db_rows("SELECT activity_id, sport, samples FROM garmin_activities ORDER BY 1") == [
        (111, "Running", 0), (AID, "Trail running", 120)]
    # What a detail page asks: the activity with its headline, its heart rate, its zones.
    assert _db_rows(f"SELECT a.type, g.max_speed_mps FROM activities a JOIN garmin_activities g ON g.activity_id = a.id "
                    f"WHERE a.id = {AID}") == [("trail_running", 4.2)]


def test_only_activities_whose_files_changed_are_read_again(archive, counted):
    adir = _activity(archive, AID, summary=_summary())
    index.rebuild()
    assert counted == [AID]  # conftest's activity 111 was read when the archive was made
    counted.clear()
    index.rebuild()
    assert counted == []
    # A sync of the activity writes its activity.json again (a new fetched_at) and new files.
    _activity(archive, AID, fetched="2026-11-14T09:00:00+01:00", summary=_summary(maxSpeed=5.5),
              records=_records(60))
    index.rebuild()
    assert counted == [AID]
    assert _db_rows(f"SELECT max_speed_mps, samples FROM garmin_activities WHERE activity_id = {AID}") == [(5.5, 60)]
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_samples WHERE activity_id = {AID}") == [(60,)]
    counted.clear()
    (adir / "processed" / "hr_zones.json").write_text(json.dumps(_zones()))  # a file added
    index.rebuild()
    assert counted == [AID]


def test_a_full_rebuild_makes_the_same_rows(archive, counted):
    _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits(), **_extra_files(),
              records=_records(dynamics=True))
    _activity(archive, 333, date="2026-11-12", kind="road_biking", records=_records(foot=False, start="2026-11-12T06:00:00"))
    index.rebuild()
    _activity(archive, 333, date="2026-11-12", kind="road_biking", fetched="later",
              records=_records(90, foot=False, start="2026-11-12T06:00:00"))
    index.rebuild()
    incremental = _tables()
    assert all(incremental[t] for t in xa.TABLES), [t for t in xa.TABLES if not incremental[t]]
    counted.clear()
    index.rebuild(full=True)
    assert sorted(counted) == [111, AID, 333] and _tables() == incremental
    paths.DB.unlink()
    index.rebuild()
    assert _tables() == incremental


def test_removed_activities_lose_their_rows(archive):
    adir = _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits(), **_extra_files())
    index.rebuild()
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_weather WHERE activity_id = {AID}") == [(1,)]
    shutil.rmtree(adir)
    index.rebuild()
    for t in xa.TABLES:
        assert _db_rows(f'SELECT count(*) FROM "{t}" WHERE activity_id = {AID}') == [(0,)], t
    assert _db_rows("SELECT activity_id FROM garmin_activities") == [(111,)]


def test_samples_are_thinned_as_an_activity_grows_old(archive, monkeypatch, counted):
    from fitdata_garmin import config
    monkeypatch.setenv("FITDATA_ACTIVITY_SECONDS_DAYS", "3")
    config.load.cache_clear()
    _activity(archive, AID, date="2026-11-12", records=_records(start="2026-11-12T06:00:00"))
    index.rebuild()
    assert _db_rows(f"SELECT samples_every_s, samples FROM garmin_activities WHERE activity_id = {AID}") == [(1, 120)]
    # Two days later the archive's newest day is 2026-11-16: the activity is 5 days old.
    _write(archive / "garmin" / "days" / "2026" / "2026-11-16" / "day.json", {"date": "2026-11-16", "headline": {}})
    counted.clear()
    index.rebuild()
    assert counted == [AID]
    assert _db_rows(f"SELECT samples_every_s, samples FROM garmin_activities WHERE activity_id = {AID}") == [(10, 12)]
    assert _db_rows(f"SELECT t FROM garmin_activity_samples WHERE activity_id = {AID} LIMIT 3") == [(0,), (10,), (20,)]
    monkeypatch.setenv("FITDATA_ACTIVITY_SECONDS_DAYS", "0")
    config.load.cache_clear()
    index.rebuild()
    assert _db_rows("SELECT DISTINCT samples_every_s FROM garmin_activities WHERE samples > 0") == [(10,)]
    config.load.cache_clear()


def test_new_account_zones_are_used_for_activities_without_garmins(archive, counted):
    _activity(archive, AID)
    index.rebuild()
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_hr_zones WHERE activity_id = {AID}") == [(0,)]
    _write(archive / "garmin" / "account" / "heart_rate_zones.json", _account())
    counted.clear()
    index.rebuild()
    assert sorted(counted) == [111, AID]
    assert _db_rows(f"SELECT zone, seconds FROM garmin_activity_hr_zones WHERE activity_id = {AID} AND seconds > 0") == [
        (1, 40), (2, 80)]


def test_a_huge_or_damaged_activity_does_not_stop_the_index(archive, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, "fitdata")
    _activity(archive, AID, summary=_summary(), hr_zones=_zones())
    _activity(archive, 333, records="\x00garbage", summary="not json {")
    monkeypatch.setattr(xa, "MAX_FILE_BYTES", 1000)  # records.csv of AID is larger than this
    index.rebuild()
    assert "larger than" in caplog.text and "not JSON" in caplog.text
    assert _db_rows(f"SELECT samples FROM garmin_activities WHERE activity_id IN ({AID}, 333) ORDER BY 1") == [(0,), (0,)]
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_hr_zones WHERE activity_id = {AID}") == [(5,)]

    def boom(*a, **k):
        raise RuntimeError("a shape nobody expected")
    monkeypatch.setattr(xa, "activity", boom)
    index.rebuild(full=True)
    assert "files of activity 333 had a shape fitdata could not read" in caplog.text
    assert _db_rows("SELECT count(*) FROM garmin_activities") == [(3,)]
    assert _db_rows("SELECT count(*) FROM garmin_activity_samples") == [(0,)]


def test_tables_of_an_older_shape_are_made_again(archive):
    _activity(archive, AID)
    with sqlite3.connect(paths.DB) as db:
        db.execute("DROP TABLE garmin_activity_samples")
        db.execute("CREATE TABLE garmin_activity_samples (activity_id, t, hr)")
    index.rebuild()
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_samples WHERE activity_id = {AID}") == [(120,)]


def test_sql_schema_and_the_full_option(archive, run):
    _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits())
    code, _, err = run("--json", "--local", "index", "--full")
    assert code == 0, err
    code, out, err = run("--json", "sql", f"SELECT t, heart_rate FROM garmin_activity_samples WHERE activity_id = {AID} "
                         "ORDER BY t LIMIT 2")
    assert code == 0 and json.loads(out) == [{"t": 0, "heart_rate": 110}, {"t": 1, "heart_rate": 110}], err
    code, out, _ = run("--json", "schema")
    tables = json.loads(out)["tables"]
    assert tables["garmin_activity_samples"] == list(xa.SAMPLE_COLUMNS) and "garmin_activity_laps" in tables
    code, out, _ = run("--json", "describe")
    (cmd,) = [c for c in json.loads(out)["commands"] if c["name"] == "index"]
    assert [a["flag"] for a in cmd["args"]] == ["--full"] and cmd["kind"] == "write"
    code, out, _ = run("--json", "activity", str(AID))
    assert code == 0 and json.loads(out)["id"] == AID


def test_a_file_added_later_reads_the_activity_again(archive, counted):
    """Garmin's weather or gear fetched later (or a derived file made again) changes the activity's
    files, so the next index run reads it again; a file taken away takes its rows."""
    adir = _activity(archive, AID, summary=_summary())
    index.rebuild()
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_weather WHERE activity_id = {AID}") == [(0,)]
    counted.clear()
    _write(adir / "processed" / "weather.json", _weather())
    _write(adir / "processed" / "gear.json", _gear())
    _write(adir / "derived" / "time_in_zone.json", _tiz())
    index.rebuild()
    assert counted == [AID]
    assert _db_rows(f"SELECT temperature_c, condition FROM garmin_activity_weather WHERE activity_id = {AID}") == [
        (10, "Mostly Cloudy")]
    assert _db_rows(f"SELECT power_zones_source FROM garmin_activities WHERE activity_id = {AID}") == [("fit",)]
    (adir / "processed" / "gear.json").unlink()
    counted.clear()
    index.rebuild()
    assert counted == [AID] and _db_rows(f"SELECT count(*) FROM garmin_activity_gear WHERE activity_id = {AID}") == [(0,)]


def test_the_track_is_thinned_with_the_samples(archive, monkeypatch):
    from fitdata_garmin import config
    monkeypatch.setenv("FITDATA_ACTIVITY_SECONDS_DAYS", "3")
    config.load.cache_clear()
    _activity(archive, AID, date="2026-11-12", records=_records(start="2026-11-12T06:00:00"))
    index.rebuild()
    assert _db_rows(f"SELECT track_every_s, track_points FROM garmin_activities WHERE activity_id = {AID}") == [(1, 120)]
    _write(archive / "garmin" / "days" / "2026" / "2026-11-16" / "day.json", {"date": "2026-11-16", "headline": {}})
    index.rebuild()
    assert _db_rows(f"SELECT track_every_s, track_points FROM garmin_activities WHERE activity_id = {AID}") == [(10, 12)]
    # The same seconds as the samples, so a route joins its heart rate.
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_track k JOIN garmin_activity_samples s "
                    f"ON s.activity_id = k.activity_id AND s.t = k.t WHERE k.activity_id = {AID}") == [(12,)]
    config.load.cache_clear()


def test_a_huge_weather_file_is_left_out_and_the_rest_is_kept(archive, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, "fitdata")
    _activity(archive, AID, records="timestamp,heart_rate\n2026-11-14T06:00:00+00:00,120\n",
              weather=_weather() | {"pad": "x" * 5000}, gear=_gear())
    monkeypatch.setattr(xa, "MAX_FILE_BYTES", 2000)
    index.rebuild(full=True)
    assert "weather.json is larger than" in caplog.text
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_weather WHERE activity_id = {AID}") == [(0,)]
    assert _db_rows(f"SELECT count(*) FROM garmin_activity_gear WHERE activity_id = {AID}") == [(2,)]


def test_sql_and_schema_reach_every_new_table(archive, run):
    _activity(archive, AID, summary=_summary(), **_extra_files(), records=_records(dynamics=True))
    assert run("--json", "--local", "index")[0] == 0
    code, out, _ = run("--json", "schema")
    tables = json.loads(out)["tables"]
    for t in xa.TABLES:
        assert tables[t] == list(xa.columns(t)), t
    code, out, err = run("--json", "sql", f"SELECT t, lat, lon FROM garmin_activity_track WHERE activity_id = {AID} "
                         "ORDER BY t LIMIT 1")
    assert code == 0 and json.loads(out) == [{"t": 0, "lat": 0.1, "lon": 0.1}], err
    code, out, err = run("--json", "sql", 'SELECT "set_number", exercise, weight_kg FROM garmin_activity_sets '
                         f"WHERE activity_id = {AID} AND type = 'active' ORDER BY 1")
    assert code == 0 and json.loads(out)[0] == {"set_number": 1, "exercise": "Barbell bench press", "weight_kg": 60}, err


# ------------------------------------------------------------------ deriving archived activities again


def _archived_fit_activity(root: Path, aid: int, date: str = DAY, fit_bytes: bytes | None = None) -> Path:
    """An activity synced by an older fitdata: its raw FIT, records.csv and an activity.json whose
    "derived" has no version."""
    adir = _activity(root, aid, date=date, records="timestamp,heart_rate\n2026-11-14T06:00:00+00:00,120\n")
    _write(adir / "raw" / f"{aid}_ACTIVITY.fit", fit_bytes if fit_bytes is not None else _fit_file())
    manifest = json.loads((adir / "activity.json").read_text())
    _write(adir / "activity.json", manifest | {"derived": {"records": 1, "laps": 0}})
    return adir


def test_backfill_derives_archived_activities_again_without_asking_garmin(archive, counted):
    from fakegarmin import FakeApi, FakeSession
    from fitdata_garmin import fit, sync
    adir = _archived_fit_activity(archive, AID)
    index.rebuild()
    assert _db_rows(f"SELECT zones_source, sets_source FROM garmin_activities WHERE activity_id = {AID}") == [(None, None)]
    session = FakeSession(FakeApi())
    sync.backfill(session, max_days=0)
    assert session.calls == 0  # nothing fetched: the FIT is already in the archive
    assert (adir / "derived" / "time_in_zone.json").exists() and (adir / "derived" / "sets.json").exists()
    assert json.loads((adir / "activity.json").read_text())["derived"]["version"] == fit.DERIVE_VERSION
    counted.clear()
    index.rebuild()
    assert counted == [AID]
    assert _db_rows(f"SELECT zones_source, sets_source, track_points FROM garmin_activities WHERE activity_id = {AID}") == [
        ("fit", "fit", 70)]
    assert sync.rederive() == 0  # done once per DERIVE_VERSION


def test_rederive_goes_newest_first_a_few_at_a_time_and_skips_a_bad_fit(archive, caplog):
    from fitdata_garmin import fit, sync
    caplog.set_level(logging.WARNING, "fitdata")
    old = _archived_fit_activity(archive, 333, date="2026-11-10")
    new = _archived_fit_activity(archive, AID)
    bad = _archived_fit_activity(archive, 444, date="2026-11-12", fit_bytes=b"not a fit file")
    assert sync.rederive(limit=1) == 1
    assert (new / "derived" / "sets.json").exists() and not (old / "derived" / "sets.json").exists()
    assert sync.rederive() == 2
    assert "could not decode" in caplog.text and (old / "derived" / "sets.json").exists()
    manifest = json.loads((bad / "activity.json").read_text())
    assert manifest["derived"]["version"] == fit.DERIVE_VERSION and "error" in manifest["derived"]
    assert (bad / "derived" / "records.csv").exists()  # its files stay as they were
    assert sync.rederive() == 0


def test_a_freshly_synced_activity_is_not_derived_again(tmp_path, monkeypatch):
    from datetime import date

    from conftest import use
    from fakegarmin import FakeApi, FakeSession, activity
    from fitdata_garmin import sync
    use(tmp_path, monkeypatch)
    sync.sync_recent(FakeSession(FakeApi([activity(77, f"{date.today()} 07:00:00")])), days=1)
    assert sync.rederive() == 0


@pytest.mark.parametrize("value", ["-1", "x", "3661"])
def test_a_bad_seconds_setting_is_said_in_plain_words(tmp_path, monkeypatch, value):
    from fitdata_garmin import config
    from fitdata_garmin.errors import ConfigProblem
    monkeypatch.setenv("FITDATA_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("FITDATA_ACTIVITY_SECONDS_DAYS", value)
    config.load.cache_clear()
    with pytest.raises(ConfigProblem, match="activity_seconds_days"):
        config.load()
    config.load.cache_clear()


# ------------------------------------------------------------------ the sample data

FIXTURE = Path(__file__).resolve().parents[1] / "ui" / "fixtures" / "fitdata-sample.db"


def test_the_sample_has_the_workouts_a_detail_page_needs():
    con = sqlite3.connect(f"file:{FIXTURE}?mode=ro", uri=True)
    try:
        def one(sql):
            return con.execute(sql).fetchone()

        # A run of about 40 minutes, every second, with speed and distance.
        assert one("SELECT count(*) FROM activities a JOIN garmin_activities g ON g.activity_id = a.id "
                   "WHERE a.type = 'running' AND g.samples_every_s = 1 AND a.elapsed_s BETWEEN 2100 AND 2700 "
                   "AND g.samples > 2000")[0] >= 1
        assert one("SELECT count(*) FROM garmin_activity_samples s JOIN activities a ON a.id = s.activity_id "
                   "WHERE a.type = 'running' AND s.speed_mps > 0 AND s.distance_m > 0")[0] > 0
        # A ride with power and cadence, a strength session without distance, a workout without heart rate.
        assert one("SELECT count(*) FROM garmin_activity_samples s JOIN activities a ON a.id = s.activity_id "
                   "WHERE a.type = 'road_biking' AND s.power_w > 0 AND s.cadence > 0")[0] > 0
        assert one("SELECT count(*) FROM activities a JOIN garmin_activities g ON g.activity_id = a.id "
                   "WHERE a.type = 'strength_training' AND a.distance_m = 0 AND g.samples > 0")[0] >= 1
        assert one("SELECT count(*) FROM activities a JOIN garmin_activities g ON g.activity_id = a.id "
                   "WHERE a.avg_hr IS NULL AND g.samples > 0 AND NOT EXISTS (SELECT 1 FROM garmin_activity_samples s "
                   "WHERE s.activity_id = a.id AND s.heart_rate IS NOT NULL)")[0] >= 1
        # Each source and fallback appears.
        def sources(col):
            return {r for (r,) in con.execute(f"SELECT DISTINCT {col} FROM garmin_activities")}
        assert sources("samples_source") == {"fit", "garmin", None}
        assert sources("zones_source") == {"garmin", "fit", "computed", None}
        assert sources("laps_source") == {"garmin", "fit"}
        assert sources("track_source") == {"fit", "garmin", None}
        for col in ("power_zones_source", "splits_source", "sets_source"):
            assert sources(col) == {"garmin", "fit", None}, col
        assert sources("split_summaries_source") == {"garmin", "fit", None}
        # A recent run with running dynamics, its route, weather and shoes.
        assert one("SELECT count(*) FROM activities a JOIN garmin_activities g ON g.activity_id = a.id "
                   "WHERE a.type = 'running' AND g.samples_every_s = 1 AND g.track_points > 2000 "
                   "AND g.avg_ground_contact_ms > 0 AND g.start_lat IS NOT NULL "
                   "AND EXISTS (SELECT 1 FROM garmin_activity_weather w WHERE w.activity_id = a.id) "
                   "AND EXISTS (SELECT 1 FROM garmin_activity_gear r WHERE r.activity_id = a.id AND r.type = 'Shoes') "
                   "AND EXISTS (SELECT 1 FROM garmin_activity_samples s WHERE s.activity_id = a.id "
                   "AND s.stride_length_m > 0 AND s.vertical_oscillation_cm > 0 AND s.power_w > 0)")[0] >= 1
        # A ride with power zones and a power curve; a strength session with its sets.
        assert one("SELECT count(*) FROM activities a WHERE a.type = 'road_biking' "
                   "AND EXISTS (SELECT 1 FROM garmin_activity_power_zones z WHERE z.activity_id = a.id AND z.seconds > 0) "
                   "AND (SELECT count(*) FROM garmin_activity_power_curve c WHERE c.activity_id = a.id) >= 10")[0] >= 1
        assert one("SELECT count(*) FROM garmin_activity_sets s JOIN activities a ON a.id = s.activity_id "
                   "WHERE a.type = 'strength_training' AND s.type = 'active' AND s.reps > 0 AND s.weight_kg > 0 "
                   "AND s.exercise IS NOT NULL")[0] >= 4
        assert one("SELECT count(*) FROM garmin_activity_splits WHERE kind IN ('run', 'stand', 'warmup', 'active')")[0] > 0
        assert one("SELECT count(*) FROM garmin_activity_personal_records WHERE record = '5 km'")[0] == 1
        # Positions only in the track and the route columns, all in the open sea near 0 N 0 E.
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            found = [c for c in cols if c.split("_")[-1] in ("lat", "lon", "long", "latitude", "longitude", "polyline")
                     or "position" in c]
            assert not found or t in (xa.TRACK, xa.HEADLINE), t
        assert one("SELECT count(*) FROM garmin_activity_track WHERE abs(lat) > 1 OR abs(lon) > 1")[0] == 0
        assert one("SELECT count(*) FROM garmin_activities WHERE abs(max_lat) > 1 OR abs(max_lon) > 1")[0] == 0
    finally:
        con.close()


def test_both_storage_backends_give_the_same_detail(backend, counted):
    from fitdata_garmin import storage
    a = storage.archive(write=True)
    akey = f"{paths.day_key(DAY)}/activities/0700-trail_running-{AID}"
    a.write_json(f"{paths.day_key(DAY)}/day.json", {"date": DAY, "headline": {}})
    a.write_json(f"{akey}/activity.json", {"id": AID, "date": DAY, "type": "trail_running", "start_utc": START_UTC,
                                          "start_local": START_LOCAL})
    a.write(f"{akey}/derived/records.csv", _records().encode())
    a.write_json(f"{akey}/processed/hr_zones.json", _zones())
    a.write_json(f"{akey}/processed/splits.json", _splits())
    storage.close_all()
    index.rebuild()
    index.rebuild()
    assert counted == [AID]  # the second run reads nothing again
    assert _db_rows("SELECT count(*), max(t) FROM garmin_activity_samples") == [(120, 119)]
    assert _db_rows("SELECT count(*) FROM garmin_activity_hr_zones") == [(5,)]
    assert _db_rows("SELECT count(*) FROM garmin_activity_laps") == [(2,)]
