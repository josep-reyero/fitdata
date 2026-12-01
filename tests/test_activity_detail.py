"""Each activity's detail in the index (apps/fitdata_garmin/extract_activity.py): its headline, its
samples, its time in heart-rate zones and its laps, from the FIT-derived files or Garmin's, with
the fallbacks, the gaps and the odd files an archive has; and how the index keeps them up to date
(only what changed is read again, a full rebuild makes the same rows, removed files remove rows).
Every value here is made up."""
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


def _records(n: int = 120, hr: bool = True, foot: bool = True, start: str = "2026-11-14T06:00:00") -> str:
    """records.csv as fit.derive_activity writes it (the FIT's names and units)."""
    head = "timestamp,position_lat,position_long,distance,enhanced_speed,enhanced_altitude," + \
        ("heart_rate," if hr else "") + "cadence,fractional_cadence,power,temperature"
    lines = [head]
    h, m = int(start[11:13]), int(start[14:16])
    for i in range(n):
        s = i % 60
        mm = m + i // 60
        ts = f"{start[:11]}{h + mm // 60:02d}:{mm % 60:02d}:{s:02d}+00:00"
        row = [ts, "1193046", "1193046", f"{i * 3.0:.1f}", "3.012", "101.25"] + ([str(110 + i // 4)] if hr else []) + \
            ["85" if foot else "90", "0.5" if foot else "", "" if foot else "210", "12"]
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


def _files(**kw) -> dict[str, bytes]:
    out = {}
    for name, data in kw.items():
        rel = {"summary": "processed/summary.json", "details": "processed/details.json", "splits": "processed/splits.json",
               "hr_zones": "processed/hr_zones.json", "records": "derived/records.csv", "laps": "derived/laps.csv",
               "session": "derived/session.json"}[name]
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
        "activity_id", "t", "at", "heart_rate", "speed_mps", "cadence", "power_w", "altitude_m", "distance_m", "temperature_c")
    first = dict(zip(xa.SAMPLE_COLUMNS, rows[0]))
    # Local time from the activity's own offset; cadence in steps per minute on foot (85.5 strides x 2).
    assert first == {"activity_id": AID, "t": 0, "at": "2026-11-14 07:00:00", "heart_rate": 110, "speed_mps": 3.012,
                     "cadence": 171, "power_w": None, "altitude_m": 101.2, "distance_m": 0, "temperature_c": 12}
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
                       "cadence": 168, "power_w": None, "altitude_m": 50, "distance_m": 12, "temperature_c": 8}
    assert got[xa.HEADLINE][0]["samples_source"] == "garmin"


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


def test_no_table_has_a_position():
    for name in xa.TABLES:
        assert not any(c.split("_")[-1] in ("lat", "lon", "long", "latitude", "longitude", "polyline")
                       or "position" in c for c in xa.columns(name)), name


def test_an_activity_without_files_has_only_its_headline_row():
    got = _extract({})
    assert got[xa.SAMPLES] == got[xa.ZONES] == got[xa.LAPS] == []
    head = got[xa.HEADLINE][0]
    assert head["activity_id"] == AID and head["sport"] == "Trail running" and head["samples"] == 0
    assert head["samples_source"] is None and head["samples_every_s"] is None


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
                       splits=_scramble(_splits(), rng), records=records)
        got = _extract(files, zones=_scramble(_account(), rng))
        for r in got[xa.SAMPLES]:
            assert isinstance(r[1], int) and (r[3] is None or 1 <= r[3] <= 300)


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
    _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits())
    _activity(archive, 333, date="2026-11-12", kind="road_biking", records=_records(foot=False, start="2026-11-12T06:00:00"))
    index.rebuild()
    _activity(archive, 333, date="2026-11-12", kind="road_biking", fetched="later",
              records=_records(90, foot=False, start="2026-11-12T06:00:00"))
    index.rebuild()
    incremental = _tables()
    counted.clear()
    index.rebuild(full=True)
    assert sorted(counted) == [111, AID, 333] and _tables() == incremental
    paths.DB.unlink()
    index.rebuild()
    assert _tables() == incremental


def test_removed_activities_lose_their_rows(archive):
    adir = _activity(archive, AID, summary=_summary(), hr_zones=_zones(), splits=_splits())
    index.rebuild()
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
        assert {r for (r,) in con.execute("SELECT DISTINCT samples_source FROM garmin_activities")} == {"fit", "garmin", None}
        assert {r for (r,) in con.execute("SELECT DISTINCT zones_source FROM garmin_activities")} == {"garmin", "computed", None}
        assert {r for (r,) in con.execute("SELECT DISTINCT laps_source FROM garmin_activities")} == {"garmin", "fit"}
        # No positions anywhere in the index.
        for (t,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            assert not any(c.split("_")[-1] in ("lat", "lon", "long", "latitude", "longitude", "polyline")
                           or "position" in c for c in cols), t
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
