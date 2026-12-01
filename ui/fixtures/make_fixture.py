"""Make the synthetic sample index the dashboards are tested and previewed against.

Every number here is made up by a seeded random generator. Nothing comes from a real watch
or a real account.

The script writes a small fake archive into a temporary folder, as `fitdata garmin sync` would:
day.json, activity.json and, for every day, the processed/<source>.json files in the shapes
Garmin Connect returns them (daily summary, heart rate, stress and Body Battery every few
minutes, sleep with its stages, HRV, readiness, training status, weigh-ins...). Then it runs
fitdata-garmin's own indexer on it, which writes through apps/fitdata_garmin/schema.sql. So the
sample has exactly what a real `fitdata.sqlite` has: the shared tables' rows (days__rows,
activities__rows, all with source = 'fitdata-garmin'), their views (days, activities), and
fitdata-garmin's own tables (garmin_files, garmin_sleep, garmin_daily, garmin_training,
garmin_body_battery_events, garmin_samples, garmin_sleep_stages, and each workout's
garmin_activities, garmin_activity_samples, garmin_activity_track, garmin_activity_hr_zones,
garmin_activity_power_zones, garmin_activity_power_curve, garmin_activity_laps,
garmin_activity_splits, garmin_activity_split_summaries, garmin_activity_sets,
garmin_activity_weather, garmin_activity_gear, garmin_activity_personal_records).

It covers 120 days (2026-01-05 to 2026-05-04) and about 35 activities, with the gaps a real
archive has: a few days without the watch, one day missing from the archive, nights without
sleep or HRV data, a sick week without training, an activity without heart rate, a strength
session without distance, a pool swim (distance and pace per 100 m, no GPS or altitude, no
weather, wrist heart rate with gaps), an activity of type "other" (time and heart rate only),
a day without Body Battery, files that are empty, of the wrong shape or not JSON at all, and a
last day that is still in progress (its series stop at 13:20). The series through the day are
kept for the last 7 days only, so the file stays small.

Every workout has the files sync keeps for it: Garmin's summary, time in zones and laps
(processed/summary.json, hr_zones.json, splits.json), its power zones, typed splits and their
totals, exercise sets, weather, gear and personal records where Garmin has them, and the
FIT-derived records.csv, laps.csv, session.json and (for some) time_in_zone.json, splits.json and
sets.json, all made from one second-by-second series (activity_files). The index keeps samples
and routes every second for the last 14 days (a 39-minute run with running dynamics, running
power, its route, weather and shoes; a ride with power zones and a power curve) and every 10
seconds before (strength sessions with their sets, a run without heart rate). Some are odd on
purpose: a hike with Garmin's chart series (details.json) and no FIT file, a strength session
without Garmin's zones (worked out from the account's zones) and with its sets only in the FIT,
a run whose zones and one whose typed splits come only from the FIT, an indoor ride without
Garmin's laps or power zones (both from the FIT), a run without weather, a summary that is not
JSON and a records.csv that is not a CSV. The GPS positions lie in the open sea near 0 N 0 E.

The "new watch" variant is an account that has just started: the watch was put on at 10:40 on
the first of 5 days (2026-04-30 to 2026-05-04), so there are 4 nights of sleep, no activities,
no weigh-ins, no water, no fitness age, no training status, no HRV baseline and no race
predictions yet. The dashboards are tested against both.

Run from the repository folder:

    uv run python ui/fixtures/make_fixture.py            # writes ui/fixtures/fitdata-sample.db
    uv run python ui/fixtures/make_fixture.py --variant new-watch
                                                         # writes ui/fixtures/new-watch/fitdata-new-watch.db
    uv run python ui/fixtures/make_fixture.py --out /tmp/fitdata.sqlite
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent

SEED = 20260105
START = date(2026, 1, 5)
DAYS = 120
END = START + timedelta(days=DAYS - 1)  # 2026-05-04, treated as "today" by the generator

# The variants: (first day, number of days, where it is written by default). Both end on the same
# day, so the tests use one "today" for both.
VARIANTS = {
    "sample": (date(2026, 1, 5), 120, HERE / "fitdata-sample.db"),
    "new-watch": (date(2026, 4, 30), 5, HERE / "new-watch" / "fitdata-new-watch.db"),
}
NEW_WATCH = False              # set by use(): an account that has just started
SETUP = timedelta(hours=10, minutes=40)  # the new watch was put on at 10:40 on its first day


def use(variant: str) -> None:
    """Make the generator write this variant (module settings, as the script runs once)."""
    global START, DAYS, END, NEW_WATCH
    START, DAYS, _ = VARIANTS[variant]
    END = START + timedelta(days=DAYS - 1)
    NEW_WATCH = variant == "new-watch"

# Keys of sync._day_headline and sync._activity_headline, in their order. tests/test_dashboards.py
# checks these against fitdata itself, so a new headline field shows up as a failing test.
DAY_HEADLINE_KEYS = (
    "steps", "distance_m", "calories", "active_calories", "floors_up", "resting_hr", "min_hr",
    "max_hr", "stress_avg", "body_battery_high", "body_battery_low", "intensity_minutes",
    "sleep_seconds", "sleep_score", "hrv_last_night_avg", "hrv_status", "training_readiness",
    "vo2max_running", "training_status",
)
ACTIVITY_HEADLINE_KEYS = (
    "id", "name", "type", "parent_type", "event_type", "start_local", "start_utc", "duration_s",
    "moving_s", "elapsed_s", "distance_m", "ascent_m", "descent_m", "avg_hr", "max_hr",
    "avg_speed_mps", "calories", "aerobic_te", "anaerobic_te", "te_label", "training_load",
    "vo2max", "avg_power", "avg_cadence", "device", "location",
)

NO_WATCH = {38, 39, 40}        # watch left at home / charging: zero-filled days, has_data false
MISSING = {77}                 # a day that never made it into the archive (no row at all)
SICK = set(range(58, 64))      # higher resting HR, lower HRV, no training
NAPS = {44, 71, 96, 117}       # afternoon naps
INTRADAY_DAYS = 7              # the sample keeps the series through the day for its last 7 days only
SECONDS_DAYS = 14              # and each workout's samples every second for its last 14 days (older: every 10 s)
FAKE_DEVICE = 1000000001

# Garmin activity type key -> (default activity name, parent type id). The ids are made up.
KINDS = {
    "running": ("Morning Run", 1),
    "trail_running": ("Trail Run", 1),
    "road_biking": ("Road Ride", 2),
    "indoor_cycling": ("Indoor Cycling", 2),
    "hiking": ("Hike", 3),
    "walking": ("Walk", 9),
    "strength_training": ("Strength", 29),
    "lap_swimming": ("Pool Swim", 26),
    "other": ("Other", 4),
}
# Workouts added on fixed days, outside the random plan (and from their own random stream, so the
# rest of the sample stays as it is): a pool swim and an activity of type "other" (no distance).
EXTRA = {115: ["lap_swimming"], 117: ["other"]}
# A pool swim: (metres, rest after it in seconds) per interval, in a 25 m pool.
SWIM_SET = [(300, 30), (200, 20), (200, 20), (200, 20), (200, 30), (100, 20), (300, 0)]
POOL_M = 25


def _r1(x: float | None) -> float | None:
    return None if x is None else round(x, 1)


def _te_label(aerobic: float | None, anaerobic: float | None) -> str | None:
    if aerobic is None:
        return None
    if (anaerobic or 0) >= 2.5:
        return "ANAEROBIC_CAPACITY"
    if aerobic >= 4.2:
        return "VO2MAX"
    if aerobic >= 3.6:
        return "THRESHOLD"
    if aerobic >= 3.0:
        return "TEMPO"
    if aerobic >= 2.0:
        return "AEROBIC_BASE"
    return "RECOVERY"


def _utc_offset(d: date) -> int:
    # A made-up central-European clock: one hour ahead in winter, two from the last Sunday of March.
    return 2 if d >= date(2026, 3, 29) else 1


def plan_activities(rng: random.Random) -> dict[int, list[str]]:
    """Which kinds of activity happen on which day index."""
    plan: dict[int, list[str]] = {}
    if NEW_WATCH:  # nothing recorded on the watch yet
        return plan
    for i in range(DAYS):
        if i in NO_WATCH or i in MISSING or i in SICK or i == DAYS - 1:
            continue
        wd = (START + timedelta(days=i)).weekday()  # 0 = Monday
        kinds: list[str] = []
        if wd == 1 and rng.random() < 0.55:
            kinds.append("running")
        if wd == 3 and rng.random() < 0.4:
            kinds.append("running" if rng.random() < 0.7 else "indoor_cycling")
        if wd == 5 and rng.random() < 0.5:
            kinds.append("trail_running" if rng.random() < 0.6 else "hiking")
        if wd == 6 and rng.random() < 0.3:
            kinds.append("road_biking")
        if wd == 0 and rng.random() < 0.15:
            kinds.append("strength_training")
        if wd == 2 and rng.random() < 0.12:
            kinds.append("walking")
        if kinds:
            plan[i] = kinds
    return plan


def make_activity(rng: random.Random, n: int, d: date, kind: str, vo2: float) -> dict:
    name, parent = KINDS[kind]
    hour = {"running": 7, "trail_running": 9, "road_biking": 10, "hiking": 9}.get(kind, 18)
    start = datetime(d.year, d.month, d.day, hour, rng.randrange(0, 60), rng.randrange(0, 60))
    distance = ascent = descent = power = cadence = None
    if kind == "running":
        km = rng.uniform(5, 13)
        pace = rng.uniform(300, 350)
        moving = km * pace
        distance, ascent = km * 1000, km * rng.uniform(4, 12)
        avg_hr, cadence = rng.uniform(140, 158), rng.uniform(164, 178)
    elif kind == "trail_running":
        km = rng.uniform(9, 20)
        moving = km * rng.uniform(390, 480)
        distance, ascent = km * 1000, km * rng.uniform(35, 65)
        avg_hr, cadence = rng.uniform(136, 152), rng.uniform(156, 170)
    elif kind == "road_biking":
        km = rng.uniform(30, 70)
        moving = km / rng.uniform(24, 29) * 3600
        distance, ascent = km * 1000, km * rng.uniform(6, 14)
        avg_hr, cadence, power = rng.uniform(124, 142), rng.uniform(80, 90), rng.uniform(170, 215)
    elif kind == "indoor_cycling":
        moving = rng.uniform(40, 60) * 60
        avg_hr, cadence, power = rng.uniform(128, 145), rng.uniform(85, 95), rng.uniform(180, 225)
    elif kind == "hiking":
        km = rng.uniform(8, 16)
        moving = km * rng.uniform(720, 900)
        distance, ascent = km * 1000, km * rng.uniform(50, 80)
        avg_hr = rng.uniform(108, 124)
    elif kind == "walking":
        km = rng.uniform(3, 6)
        moving = km * rng.uniform(660, 760)
        distance, ascent = km * 1000, km * rng.uniform(2, 8)
        avg_hr = rng.uniform(92, 104)
    else:  # strength_training: Garmin reports 0 distance and no ascent
        moving = rng.uniform(35, 55) * 60
        distance = 0.0
        avg_hr = rng.uniform(102, 118)
    if ascent is not None:
        descent = ascent * rng.uniform(0.92, 1.05)
    duration = moving * rng.uniform(1.0, 1.08)
    elapsed = duration * rng.uniform(1.0, 1.04)
    hard = {"running": (2.6, 4.4), "trail_running": (2.8, 4.0), "road_biking": (2.2, 3.6),
            "indoor_cycling": (2.8, 4.3), "hiking": (1.8, 2.9), "walking": (0.8, 1.6),
            "strength_training": (1.0, 2.4)}[kind]
    aerobic = rng.uniform(*hard)
    anaerobic = rng.uniform(0, 2.8 if kind in ("running", "indoor_cycling") else 1.2)
    max_hr = avg_hr + rng.uniform(14, 30)
    # Realistic holes: one run with a heart-rate sensor that dropped out, one walk Garmin did not rate.
    if n == 11:
        avg_hr = max_hr = None
        aerobic = anaerobic = None
    if kind == "walking" and n % 2 == 0:
        aerobic = anaerobic = None
    load = None if aerobic is None else aerobic * duration / 60 * rng.uniform(0.9, 1.3)
    aid = 1000000 + n
    return {
        "id": aid,
        "name": name if not (kind == "running" and start.hour >= 17) else "Evening Run",
        "type": kind,
        "parent_type": parent,
        "event_type": "uncategorized",
        "start_local": start.strftime("%Y-%m-%d %H:%M:%S"),
        "start_utc": (start - timedelta(hours=_utc_offset(d))).strftime("%Y-%m-%d %H:%M:%S"),
        "duration_s": round(duration, 1),
        "moving_s": round(moving, 1),
        "elapsed_s": round(elapsed, 1),
        "distance_m": None if distance is None else round(distance, 1),
        "ascent_m": None if ascent is None else round(ascent),
        "descent_m": None if descent is None else round(descent),
        "avg_hr": None if avg_hr is None else round(avg_hr),
        "max_hr": None if max_hr is None else round(max_hr),
        "avg_speed_mps": round(distance / moving, 3) if distance else (0.0 if distance == 0 else None),
        "calories": round(duration / 60 * rng.uniform(7, 12)),
        "aerobic_te": _r1(aerobic),
        "anaerobic_te": _r1(anaerobic),
        "te_label": _te_label(_r1(aerobic), _r1(anaerobic)),
        "training_load": None if load is None else round(load / 2, 1),
        "vo2max": round(vo2) if kind in ("running", "trail_running") else None,
        "avg_power": None if power is None else round(power),
        "avg_cadence": None if cadence is None else round(cadence),
        "device": FAKE_DEVICE,
        "location": None,
    }


def make_extra_activity(n: int, d: date, kind: str) -> dict:
    """The pool swim and the "other" workout of EXTRA: a lap swim with distance and pace per 100 m
    but no GPS or altitude, its wrist heart rate with gaps; an "other" with time and heart rate only."""
    rng = random.Random(SEED * 19 + n)
    name, parent = KINDS[kind]
    if kind == "lap_swimming":
        start = datetime(d.year, d.month, d.day, 18, 32, 10)
        distance = float(sum(m for m, _ in SWIM_SET))
        moving = distance / 100 * 116.0  # about 1:56 per 100 m
        elapsed = moving + sum(r for _, r in SWIM_SET)
        duration, avg_hr, max_hr, aerobic, anaerobic, calories = elapsed, 131, 157, 2.7, 0.4, 342
    else:
        start = datetime(d.year, d.month, d.day, 11, 5, 40)
        distance, moving = None, 2700.0
        elapsed = duration = moving
        avg_hr, max_hr, aerobic, anaerobic, calories = 117, 149, 1.9, 0.6, 296
    load = aerobic * duration / 60 * rng.uniform(0.9, 1.1) / 2
    return {
        "id": 1000000 + n, "name": name, "type": kind, "parent_type": parent, "event_type": "uncategorized",
        "start_local": start.strftime("%Y-%m-%d %H:%M:%S"),
        "start_utc": (start - timedelta(hours=_utc_offset(d))).strftime("%Y-%m-%d %H:%M:%S"),
        "duration_s": round(duration, 1), "moving_s": round(moving, 1), "elapsed_s": round(elapsed, 1),
        "distance_m": distance, "ascent_m": None, "descent_m": None, "avg_hr": avg_hr, "max_hr": max_hr,
        "avg_speed_mps": round(distance / moving, 3) if distance else None, "calories": calories,
        "aerobic_te": aerobic, "anaerobic_te": anaerobic, "te_label": _te_label(aerobic, anaerobic),
        "training_load": round(load, 1), "vo2max": None, "avg_power": None, "avg_cadence": None,
        "device": FAKE_DEVICE, "location": None,
    }


def _gmt_text(t: datetime) -> str:
    """Garmin's GMT text form: 2026-03-14T06:42:00.0"""
    return t.strftime("%Y-%m-%dT%H:%M:%S") + ".0"


def _ms(t: datetime) -> int:
    return int((t - datetime(1970, 1, 1)).total_seconds() * 1000)


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


class Night:
    """One night's made-up sleep: a hypnogram (stages in cycles of about 90 minutes), its totals and
    the series Garmin reports during it. Times are GMT; `off` is the local clock's offset."""

    def __init__(self, rng: random.Random, wake_day: date, target_s: int, rest: float, hrv: float, sick: bool,
                 bb_start: float, bb_end: float):
        off = timedelta(hours=_utc_offset(wake_day))
        weekend = wake_day.weekday() >= 5
        bed_local = datetime(wake_day.year, wake_day.month, wake_day.day) - timedelta(
            minutes=rng.gauss(55 if not weekend else 20, 22))  # around 23:00, later before weekend mornings
        self.off = off
        self.start = bed_local - off
        segs: list[tuple[int, int]] = []  # (stage 0 deep / 1 light / 2 REM / 3 awake, minutes)
        asleep = 0
        cycle = 0
        while asleep < target_s // 60:
            early = cycle < 2
            plan = [(1, rng.randint(12, 28)), (0, rng.randint(25, 45) if early else rng.randint(0, 14)),
                    (1, rng.randint(8, 20)), (2, rng.randint(6, 14) if early else rng.randint(18, 34))]
            for stage, m in plan:
                if m:
                    segs.append((stage, m))
                    asleep += m
            if rng.random() < (0.55 if sick else 0.35):
                segs.append((3, rng.randint(2, 7)))
            cycle += 1
        self.segments: list[tuple[datetime, datetime, int]] = []
        t = self.start
        for stage, m in segs:
            self.segments.append((t, t + timedelta(minutes=m), stage))
            t += timedelta(minutes=m)
        self.end = t
        self.totals = {k: 60 * sum(m for st, m in segs if st == k) for k in range(4)}
        self.sleep_s = self.totals[0] + self.totals[1] + self.totals[2]
        self.awake_count = sum(1 for st, _ in segs if st == 3)
        self.rest, self.hrv, self.rng = rest, hrv, rng
        self.bb_start, self.bb_end = bb_start, bb_end

    def stage_at(self, t: datetime) -> int:
        for a, b, st in self.segments:
            if a <= t < b:
                return st
        return 3

    def every(self, minutes: int):
        t = self.start
        while t < self.end:
            yield t
            t += timedelta(minutes=minutes)

    def heart(self, t: datetime) -> int:
        st = self.stage_at(t)
        return round(self.rest + {0: 1.0, 1: 3.5, 2: 6.0, 3: 11.0}[st] + self.rng.gauss(0, 1.3))

    def body_battery(self, t: datetime) -> int:
        f = (t - self.start) / (self.end - self.start)
        return round(self.bb_start + (self.bb_end - self.bb_start) * (1 - (1 - f) ** 1.6))


def make_day(rng: random.Random, i: int, d: date, acts: list[dict], vo2: float, prev_load: float,
             state: dict) -> tuple[dict, dict[str, object]]:
    """day.json and the processed/<source>.json files of one day, in Garmin's shapes."""
    fetched = datetime(d.year, d.month, d.day, 6, 20) + timedelta(days=1 if d < END else 0, hours=0 if d < END else 7)
    base = {"date": d.isoformat(), "fetched_at": fetched.isoformat(timespec="seconds") + "+01:00",
            "complete": (END - d).days >= 2}
    off = timedelta(hours=_utc_offset(d))
    midnight = datetime(d.year, d.month, d.day) - off  # local midnight, in GMT
    stamps = {"startTimestampGMT": _gmt_text(midnight), "endTimestampGMT": _gmt_text(midnight + timedelta(days=1)),
              "startTimestampLocal": _gmt_text(midnight + off), "endTimestampLocal": _gmt_text(midnight + off + timedelta(days=1))}
    if i in NO_WATCH:
        # What Garmin returns for a day the watch was not worn: zeros, a resting calorie estimate,
        # empty series and records full of nulls.
        headline = dict.fromkeys(DAY_HEADLINE_KEYS)
        headline.update(steps=0, distance_m=0, calories=1810, active_calories=0, floors_up=0, intensity_minutes=0)
        processed = {
            "daily_summary": {"calendarDate": d.isoformat(), "totalSteps": 0, "totalDistanceMeters": 0,
                              "totalKilocalories": 1810.0, "activeKilocalories": 0.0, "bmrKilocalories": 1810.0,
                              "dailyStepGoal": state["goal"], "floorsAscended": 0.0, "floorsDescended": 0.0,
                              "moderateIntensityMinutes": 0, "vigorousIntensityMinutes": 0, "restingHeartRate": None,
                              "minHeartRate": None, "maxHeartRate": None, "averageStressLevel": -1, "maxStressLevel": -1,
                              "includesWellnessData": False},
            "heart_rate": {**stamps, "heartRateValues": None, "restingHeartRate": None},
            "stress": {**stamps, "stressValuesArray": [], "bodyBatteryValuesArray": []},
            "sleep": {"dailySleepDTO": {"calendarDate": d.isoformat(), "sleepTimeSeconds": None, "sleepScores": None}},
            "hrv": {}, "body_battery": [], "steps": [], "training_readiness": [], "spo2": {"averageSpO2": None},
        }
        return {**base, "has_data": False, "headline": headline}, processed

    trend = i / DAYS
    sick = i in SICK
    rest = 54.5 - 3.0 * trend + rng.gauss(0, 1.1) + (5.5 if sick else 0) + (1.5 if prev_load > 150 else 0)
    hrv = 57 + 6 * trend + rng.gauss(0, 5) - (14 if sick else 0) - (4 if prev_load > 150 else 0)
    weekend = d.weekday() >= 5
    sleep_h = rng.gauss(7.6 if weekend else 7.0, 0.55) - (0.6 if sick else 0)
    target_s = int(max(4.5, min(9.5, sleep_h)) * 3600 // 60 * 60)
    sleep_ok = rng.random() > 0.06 and i != 25
    if NEW_WATCH:
        sleep_ok = i > 0  # put on during the first day: its first night ends on the second morning
    hrv_ok = sleep_ok and rng.random() > 0.05
    hrv_v = round(hrv)
    status = "BALANCED" if hrv_v >= 50 else ("UNBALANCED" if hrv_v >= 44 else "LOW")
    if NEW_WATCH:
        status = None  # Garmin gives an HRV status only once it has learnt a baseline (about 3 weeks)
    bb_wake = round(_clip(rng.gauss(78 if not sick else 52, 9), 35, 100))
    night = Night(rng, d, target_s, rest, hrv, sick, state["bb_evening"], bb_wake) if sleep_ok else None
    sleep_s = night.sleep_s if night else None
    score = (round(_clip(52 + (sleep_s / 3600 - 6) * 13 + rng.gauss(0, 6) - (12 if sick else 0), 35, 96))
             if night else None)
    readiness = (round(_clip((score or 60) * 0.55 + (hrv - 45) * 0.9 - prev_load / 8 + rng.gauss(0, 7), 5, 98))
                 if sleep_ok else None)

    act_steps = sum(int((a["distance_m"] or 0) * 1.25) for a in acts if a["type"] in ("running", "trail_running", "hiking", "walking"))
    steps = int(max(1500, rng.gauss(7800 if not sick else 3200, 2300))) + act_steps
    in_progress = d == END
    now = midnight + timedelta(hours=13, minutes=20) if in_progress else midnight + timedelta(days=1)
    if in_progress:
        steps = 4318  # the day is still in progress
    if NEW_WATCH and i == 0:
        steps = int(steps * 0.55)  # worn from 10:40 only
    move_km = steps * 0.00078
    active = round(steps * 0.04 + sum(a["calories"] for a in acts))
    vig = sum(int(a["duration_s"] // 60) for a in acts if (a["aerobic_te"] or 0) >= 3.0)
    mod = rng.randrange(5, 40) + sum(int(a["duration_s"] // 60) for a in acts if (a["aerobic_te"] or 0) < 3.0)
    floors = rng.randrange(2, 18) + sum(int((a["ascent_m"] or 0) // 3) for a in acts)
    stress_target = _clip(rng.gauss(29 if not sick else 38, 6), 12, 60)

    # Activities as (start, end) in GMT, for the series.
    spans = []
    for a in acts:
        st = datetime.fromisoformat(a["start_local"]) - off
        spans.append((st, st + timedelta(seconds=a["duration_s"]), a))

    def in_activity(t: datetime):
        return next((a for s0, s1, a in spans if s0 <= t < s1), None)

    day_start = midnight + SETUP if NEW_WATCH and i == 0 else midnight  # nothing before the watch was put on
    wake = night.end if night else (day_start if day_start > midnight else midnight + timedelta(hours=7))
    bed = midnight + timedelta(hours=23, minutes=rng.randint(-40, 30))  # tonight's bedtime (next night's sleep)

    # Heart rate every 2 minutes.
    hr_values, t, cur = [], day_start, rest + 18
    while t < now:
        a = in_activity(t)
        if night and night.start <= t < night.end:
            v = night.heart(t)
        elif t < wake or t >= bed:
            v = round(rest + 4 + rng.gauss(0, 1.5))
        elif a:
            v = round((a["avg_hr"] or 135) + rng.gauss(0, 6))
        else:
            cur = _clip(cur + rng.gauss(0, 3) + (rest + 20 - cur) * 0.08, rest + 4, rest + 60)
            v = round(cur)
        hr_values.append([_ms(t), v if rng.random() > 0.01 else None])
        t += timedelta(minutes=2)
    # Stress and Body Battery every 3 minutes (stress.json carries both).
    stress_rows, bb_rows, t, level, bb = [], [], day_start, stress_target, float(state["bb_evening"])
    drain_total = charge_total = 0.0
    while t < now:
        a = in_activity(t)
        asleep = (night and night.start <= t < night.end) or t < wake or t >= bed
        if asleep:
            sv = round(_clip(rng.gauss(12, 5), 1, 25))
            if night and night.start <= t < night.end:
                nb = night.body_battery(t)
            else:
                nb = min(100.0, bb + 0.25)
        elif a:
            sv = -2  # moving: Garmin does not measure stress during activity
            nb = bb - 0.55 - (a["aerobic_te"] or 2) * 0.12
        else:
            level = _clip(level + rng.gauss(0, 6) + (stress_target - level) * 0.15, 5, 95)
            sv = round(level) if rng.random() > 0.03 else -1  # -1: off the wrist for a moment
            nb = bb - (0.08 + level / 240)
        nb = _clip(nb, 5, 100)
        if nb > bb:
            charge_total += nb - bb
        else:
            drain_total += bb - nb
        bb = nb
        stress_rows.append([_ms(t), sv])
        bb_rows.append([_ms(t), "MEASURED", round(bb), 3.0])
        t += timedelta(minutes=3)
    bb_levels = [r[2] for r in bb_rows]
    state["bb_evening"] = round(bb)
    stress_ok = [v for _, v in stress_rows if v >= 0]
    stress_avg = round(sum(stress_ok) / len(stress_ok)) if stress_ok else None
    stress_max = max(stress_ok) if stress_ok else None
    band = {k: 0 for k in ("rest", "low", "medium", "high")}
    for v in stress_ok:
        band["rest" if v <= 25 else "low" if v <= 50 else "medium" if v <= 75 else "high"] += 180
    # Steps per 15 minutes, while awake.
    buckets = []
    t = midnight
    weights = []
    while t < midnight + timedelta(days=1):
        awake = wake <= t < bed
        a = in_activity(t)
        weights.append((t, (8 if a and a["type"] in ("running", "trail_running", "hiking", "walking") else 1) * (1 if awake else 0)
                        * rng.uniform(0.2, 1.8)))
        t += timedelta(minutes=15)
    total_w = sum(w for _, w in weights) or 1
    for t, w in weights:
        if t >= now:
            break
        buckets.append({"startGMT": _gmt_text(t), "endGMT": _gmt_text(t + timedelta(minutes=15)),
                        "steps": int(steps * w / total_w), "pushes": 0,
                        "primaryActivityLevel": "active" if w > 3 else "sedentary" if w else "sleeping",
                        "activityLevelConstant": False})
    # Respiration every 2 minutes, blood oxygen hourly during the night (when the watch measured it).
    resp_rows, t = [], day_start
    while t < now:
        asleep = (night and night.start <= t < night.end) or t < wake or t >= bed
        a = in_activity(t)
        v = (rng.gauss(13.8, 0.6) if asleep else rng.gauss(22, 3) if a else rng.gauss(15.5, 1.2))
        resp_rows.append([_ms(t), round(v) if rng.random() > 0.04 else -1])
        t += timedelta(minutes=2)
    resp_vals = [v for _, v in resp_rows if v >= 0]
    pulse_ox = night is not None and rng.random() < 0.7
    spo2_hours = []
    if pulse_ox:
        t = night.start.replace(minute=0, second=0) + timedelta(hours=1)
        while t < night.end:
            spo2_hours.append([_ms(t), round(_clip(rng.gauss(95.5, 1.2), 89, 99))])
            t += timedelta(hours=1)

    # The week's intensity minutes (Monday to Sunday), with this day.
    if d.weekday() == 0:
        state["week_mod"] = state["week_vig"] = 0
    state["week_mod"] += mod
    state["week_vig"] += vig
    # Training load: acute (7-day) and chronic (28-day) exponential averages.
    load_today = sum(a["training_load"] or 0 for a in acts)
    state["acute"] = state["acute"] + (load_today * 7 - state["acute"]) / 7
    state["chronic"] = state["chronic"] + (load_today * 7 - state["chronic"]) / 28
    state["rhr"].append(round(rest))
    state["hrv"].append(hrv_v if hrv_ok else None)
    rhr7 = round(sum(state["rhr"][-7:]) / len(state["rhr"][-7:]))
    week_hrv = [x for x in state["hrv"][-7:] if x is not None]

    headline = {
        "steps": steps,
        "distance_m": round(move_km * 1000),
        "calories": 1810 + active,
        "active_calories": active,
        "floors_up": floors,
        "resting_hr": round(rest),
        "min_hr": round(rest) - rng.randrange(2, 7),
        "max_hr": max([round(rest) + rng.randrange(55, 85)] + [a["max_hr"] or 0 for a in acts]),
        "stress_avg": stress_avg,
        # Garmin's daily summary leaves Body Battery out: the index takes it from the samples.
        "body_battery_high": None,
        "body_battery_low": None,
        "intensity_minutes": mod + 2 * vig,
        "sleep_seconds": sleep_s,
        "sleep_score": score,
        "hrv_last_night_avg": hrv_v if hrv_ok else None,
        "hrv_status": status if hrv_ok else None,
        "training_readiness": readiness,
        "vo2max_running": None,
        "training_status": None,
    }
    if in_progress:
        headline.update(intensity_minutes=mod, stress_avg=None)
    ds = d.isoformat()
    runs_today = any(a["type"] in ("running", "trail_running") for a in acts)
    hrv_points = []
    if night and hrv_ok:
        for t in night.every(5):
            hrv_points.append({"value": float(round(_clip(hrv + rng.gauss(0, 9) + (6 if night.stage_at(t) == 0 else 0), 18, 140))),
                               "startGMT": _ms(t)})
    ratio = state["acute"] / state["chronic"] if state["chronic"] > 1 else None
    status_key = ("DETRAINING" if sick else "PRODUCTIVE" if i > 70 and ratio and ratio > 0.9 else
                  "RECOVERY" if ratio and ratio < 0.7 else "MAINTAINING")
    dev = str(FAKE_DEVICE)
    balance = {dev: {"calendarDate": ds, "monthlyLoadAerobicLow": round(state["chronic"] * 2.1),
                     "monthlyLoadAerobicHigh": round(state["chronic"] * 1.3), "monthlyLoadAnaerobic": round(state["chronic"] * 0.35),
                     "monthlyLoadAerobicLowTargetMin": 210, "monthlyLoadAerobicLowTargetMax": 520,
                     "monthlyLoadAerobicHighTargetMin": 260, "monthlyLoadAerobicHighTargetMax": 560,
                     "monthlyLoadAnaerobicTargetMin": 70, "monthlyLoadAnaerobicTargetMax": 240,
                     "trainingBalanceFeedbackPhrase": "AEROBIC_HIGH_SHORTAGE" if state["chronic"] < 160 else "BALANCED",
                     "primaryTrainingDevice": True}} if i >= 14 else None
    latest_status = {dev: {"calendarDate": ds, "trainingStatus": {"PRODUCTIVE": 7, "MAINTAINING": 4, "RECOVERY": 5,
                                                                  "DETRAINING": 2}[status_key],
                           "trainingStatusFeedbackPhrase": f"{status_key}_1", "primaryTrainingDevice": True,
                           "acuteTrainingLoadDTO": {"acwrPercent": round((ratio or 0) * 50), "acwrStatus":
                                                    "OPTIMAL" if ratio and 0.8 <= ratio <= 1.4 else "LOW" if ratio else None,
                                                    "dailyTrainingLoadAcute": round(state["acute"]),
                                                    "dailyTrainingLoadChronic": round(state["chronic"]),
                                                    "minTrainingLoadChronic": round(state["chronic"] * 0.8),
                                                    "maxTrainingLoadChronic": round(state["chronic"] * 1.5),
                                                    "dailyAcuteChronicWorkloadRatio": round(ratio, 1) if ratio else None}}
                     } if i >= 7 else None
    headline["training_status"] = latest_status
    if runs_today:
        headline["vo2max_running"] = round(vo2, 1)

    def factor(pct: float, good: str, ok: str, bad: str) -> tuple[int, str]:
        pct = round(_clip(pct, 2, 100))
        return pct, good if pct >= 70 else ok if pct >= 40 else bad

    ready_doc = None
    if readiness is not None:
        sl = factor((score or 60) * 1.05, "GOOD_SLEEP", "MODERATE_SLEEP", "POOR_SLEEP")
        rec = factor(100 - prev_load / 3, "GOOD_RECOVERY", "MODERATE_RECOVERY", "POOR_RECOVERY")
        acwr = factor(100 - max(0, (ratio or 1) - 1) * 120, "GOOD_LOAD", "MODERATE_LOAD", "HIGH_LOAD")
        sth = factor(100 - stress_target * 1.2, "GOOD_STRESS_HISTORY", "MODERATE_STRESS_HISTORY", "HIGH_STRESS_HISTORY")
        hv = factor(50 + (hrv - 50) * 3, "GOOD_HRV", "MODERATE_HRV", "POOR_HRV")
        slh = factor(55 + (sum(state["sleep"][-3:]) / max(1, len(state["sleep"][-3:])) / 3600 - 6.5) * 30,
                     "GOOD_SLEEP_HISTORY", "MODERATE_SLEEP_HISTORY", "POOR_SLEEP_HISTORY")
        level_name = ("PRIME" if readiness >= 95 else "HIGH" if readiness >= 75 else "MODERATE" if readiness >= 50
                      else "LOW" if readiness >= 25 else "POOR")
        ready_doc = {"userProfilePK": 1, "calendarDate": ds, "timestamp": _gmt_text(wake + timedelta(minutes=4)),
                     "timestampLocal": _gmt_text(wake + off + timedelta(minutes=4)), "deviceId": FAKE_DEVICE,
                     "level": level_name, "feedbackLong": f"{level_name}_READY_1", "feedbackShort": f"READY_{level_name}",
                     "score": readiness, "sleepScore": score, "sleepScoreFactorPercent": sl[0],
                     "sleepScoreFactorFeedback": sl[1], "recoveryTime": round(max(0, prev_load * 6 + rng.gauss(0, 60))),
                     "recoveryTimeFactorPercent": rec[0], "recoveryTimeFactorFeedback": rec[1],
                     "acwrFactorPercent": acwr[0], "acwrFactorFeedback": acwr[1], "acuteLoad": round(state["acute"]),
                     "stressHistoryFactorPercent": sth[0], "stressHistoryFactorFeedback": sth[1],
                     "hrvFactorPercent": hv[0], "hrvFactorFeedback": hv[1],
                     "hrvWeeklyAverage": round(sum(week_hrv) / len(week_hrv)) if week_hrv else None,
                     "sleepHistoryFactorPercent": slh[0], "sleepHistoryFactorFeedback": slh[1],
                     "validSleep": True, "inputContext": "AFTER_WAKEUP_RESET", "primaryActivityTracker": True,
                     "recoveryTimeChangePhrase": None}
    if night:
        state["sleep"].append(night.sleep_s)
    readiness_list = [ready_doc] if ready_doc else []
    if ready_doc and acts:
        after = dict(ready_doc, score=max(1, readiness - rng.randint(15, 35)), inputContext="AFTER_POST_EXERCISE_RESET",
                     timestamp=_gmt_text(spans[-1][1] + timedelta(minutes=8)))
        readiness_list.append(after)

    def qual(pct: float, lo: float, hi: float) -> str:
        return "EXCELLENT" if lo <= pct <= hi else "GOOD" if lo - 5 <= pct <= hi + 5 else "FAIR" if lo - 10 <= pct <= hi + 10 else "POOR"

    sleep_doc: dict = {"dailySleepDTO": {"calendarDate": ds, "sleepTimeSeconds": None, "sleepScores": None}}
    if night:
        tot = night.totals
        pct = {k: round(100 * tot[k] / night.sleep_s) for k in range(3)}
        overall = "EXCELLENT" if score >= 90 else "GOOD" if score >= 80 else "FAIR" if score >= 60 else "POOR"
        need = round(_clip(480 + rng.gauss(0, 15) + (30 if prev_load > 150 else 0) + (25 if sick else 0), 420, 600))
        nap = 1500 if i in NAPS else 0
        sleep_doc = {
            "dailySleepDTO": {
                "id": 1, "userProfilePK": 1, "calendarDate": ds, "sleepTimeSeconds": night.sleep_s,
                "napTimeSeconds": nap, "sleepWindowConfirmed": True, "sleepWindowConfirmationType": "ENHANCED_CONFIRMED_FINAL",
                "sleepStartTimestampGMT": _ms(night.start), "sleepEndTimestampGMT": _ms(night.end),
                "sleepStartTimestampLocal": _ms(night.start + night.off), "sleepEndTimestampLocal": _ms(night.end + night.off),
                "unmeasurableSleepSeconds": 0, "deepSleepSeconds": tot[0], "lightSleepSeconds": tot[1],
                "remSleepSeconds": tot[2], "awakeSleepSeconds": tot[3], "deviceRemCapable": True, "retro": False,
                "sleepFromDevice": True,
                "averageRespirationValue": round(rng.gauss(13.8, 0.4), 1), "lowestRespirationValue": 11.0,
                "highestRespirationValue": round(rng.gauss(18, 1)), "awakeCount": night.awake_count,
                "avgSleepStress": round(rng.gauss(14 if not sick else 22, 3), 1), "ageGroup": "ADULT",
                "avgHeartRate": round(rest + 3.2 + rng.gauss(0, 0.6), 1),
                "averageSpO2Value": round(sum(v for _, v in spo2_hours) / len(spo2_hours), 1) if spo2_hours else None,
                "lowestSpO2Value": min(v for _, v in spo2_hours) if spo2_hours else None,
                "sleepScoreFeedback": f"POSITIVE_{overall}" if score >= 60 else "NEGATIVE_SHORT_SLEEP",
                "sleepScoreInsight": "POSITIVE_RESTFUL_DAY" if not sick else "NEGATIVE_STRESSFUL_DAY",
                "sleepScorePersonalizedInsight": "NONE",
                "sleepScores": {
                    "totalDuration": {"qualifierKey": qual(night.sleep_s / 3600, 7, 9), "optimalStart": 28800.0, "optimalEnd": 28800.0},
                    "stress": {"qualifierKey": "EXCELLENT" if not sick else "FAIR", "optimalStart": 0.0, "optimalEnd": 15.0},
                    "awakeCount": {"qualifierKey": "GOOD" if night.awake_count <= 2 else "FAIR", "optimalStart": 0.0, "optimalEnd": 1.0},
                    "overall": {"value": score, "qualifierKey": overall},
                    "remPercentage": {"value": pct[2], "qualifierKey": qual(pct[2], 21, 31), "optimalStart": 21.0, "optimalEnd": 31.0,
                                      "idealStartInSeconds": night.sleep_s * 0.21, "idealEndInSeconds": night.sleep_s * 0.31},
                    "restlessness": {"qualifierKey": "GOOD", "optimalStart": 0.0, "optimalEnd": 5.0},
                    "lightPercentage": {"value": pct[1], "qualifierKey": qual(pct[1], 30, 64), "optimalStart": 30.0, "optimalEnd": 64.0,
                                        "idealStartInSeconds": night.sleep_s * 0.30, "idealEndInSeconds": night.sleep_s * 0.64},
                    "deepPercentage": {"value": pct[0], "qualifierKey": qual(pct[0], 16, 33), "optimalStart": 16.0, "optimalEnd": 33.0,
                                       "idealStartInSeconds": night.sleep_s * 0.16, "idealEndInSeconds": night.sleep_s * 0.33},
                },
                "sleepVersion": 2,
                "sleepNeed": {"calendarDate": ds, "deviceId": FAKE_DEVICE, "baseline": 480, "actual": need,
                              "feedback": "INCREASED" if need > 495 else "NO_CHANGE_NO_ADJUSTMENTS",
                              "trainingFeedback": "NO_CHANGE", "sleepHistoryAdjustment": "NO_CHANGE",
                              "hrvAdjustment": "NO_CHANGE", "napAdjustment": "NO_CHANGE", "displayedForTheDay": True,
                              "recommendedBedtimeStartMins": 1350, "recommendedBedtimeEndMins": 1410,
                              "preferredActivityTracker": True},
            },
            "sleepMovement": [],
            "remSleepData": True,
            "sleepLevels": [{"startGMT": _gmt_text(a), "endGMT": _gmt_text(b), "activityLevel": float(st)}
                            for a, b, st in night.segments],
            "sleepRestlessMoments": [{"value": 1, "startGMT": _ms(t)} for t in night.every(17) if rng.random() < 0.5],
            "restlessMomentsCount": 0,
            "wellnessEpochRespirationDataDTOList": [{"startTimeGMT": _ms(t), "respirationValue": round(rng.gauss(13.8, 0.7), 1)}
                                                    for t in night.every(2)],
            "sleepHeartRate": [{"value": night.heart(t), "startGMT": _ms(t)} for t in night.every(2)],
            "sleepStress": [{"value": round(_clip(rng.gauss(14, 6), 0, 40)), "startGMT": _ms(t)} for t in night.every(3)],
            "sleepBodyBattery": [{"value": night.body_battery(t), "startGMT": _ms(t)} for t in night.every(3)],
            "skinTempDataExists": i >= 20,
            "hrvData": hrv_points,
            "breathingDisruptionData": [],
            "avgOvernightHrv": float(hrv_v) if hrv_ok else None,
            "hrvStatus": status if hrv_ok else None,
            "bodyBatteryChange": bb_wake - (night.bb_start),
            "skinTempCalibrationDays": 0 if i >= 20 else 20 - i,
            "restingHeartRate": round(rest),
        }
        sleep_doc["restlessMomentsCount"] = len(sleep_doc["sleepRestlessMoments"])
        if i >= 20:
            sleep_doc["avgSkinTempDeviationC"] = round(rng.gauss(0.0, 0.25) + (0.9 if sick else 0), 1)

    events = []
    if night:
        events.append({"eventType": "SLEEP", "eventStartTimeGmt": _gmt_text(night.start), "timezoneOffset": int(off.total_seconds() * 1000),
                       "durationInMilliseconds": int((night.end - night.start).total_seconds() * 1000),
                       "bodyBatteryImpact": bb_wake - night.bb_start, "feedbackType": "NONE",
                       "shortFeedback": "SLEEP_RESTFUL" if score >= 75 else "SLEEP_RESTLESS"})
    for s0, s1, a in spans:
        events.append({"eventType": "ACTIVITY", "eventStartTimeGmt": _gmt_text(s0), "timezoneOffset": int(off.total_seconds() * 1000),
                       "durationInMilliseconds": int((s1 - s0).total_seconds() * 1000),
                       "bodyBatteryImpact": -round((a["aerobic_te"] or 2) * 4 + (s1 - s0).total_seconds() / 900),
                       "feedbackType": "EXERCISE_TRAINING", "shortFeedback": "INTENSIVE_EXERCISE" if (a["aerobic_te"] or 0) >= 3.5 else "EXERCISE"})
    if i in NAPS:
        n0 = midnight + timedelta(hours=14, minutes=30)
        events.append({"eventType": "NAP", "eventStartTimeGmt": _gmt_text(n0), "timezoneOffset": int(off.total_seconds() * 1000),
                       "durationInMilliseconds": 1500000, "bodyBatteryImpact": 6, "feedbackType": "NONE", "shortFeedback": "NAP"})

    week_total = state["week_mod"] + 2 * state["week_vig"]
    weight = None
    if d.weekday() in (0, 3, 5) and i % 9 != 4 and not NEW_WATCH:
        weight = round(74.6 - 1.6 * trend + rng.gauss(0, 0.35), 1)
    vo2_now = round(vo2, 1)
    race5k = 1260 * (49.0 / vo2) ** 1.05
    processed: dict[str, object] = {
        "daily_summary": {
            "userProfileId": 1, "calendarDate": ds, "totalKilocalories": float(1810 + active),
            "activeKilocalories": float(active), "bmrKilocalories": 1810.0, "wellnessKilocalories": float(1810 + active),
            "totalSteps": steps, "totalDistanceMeters": round(move_km * 1000), "dailyStepGoal": state["goal"],
            "wellnessStartTimeGmt": _gmt_text(midnight), "wellnessStartTimeLocal": _gmt_text(midnight + off),
            "wellnessEndTimeGmt": _gmt_text(now), "wellnessEndTimeLocal": _gmt_text(now + off),
            "highlyActiveSeconds": int(sum((s1 - s0 for s0, s1, _ in spans), timedelta()).total_seconds()) + rng.randint(600, 2400),
            "activeSeconds": rng.randint(5000, 12000), "sedentarySeconds": rng.randint(30000, 42000),
            "sleepingSeconds": (night.sleep_s + night.totals[3]) if night else 0,
            "includesWellnessData": True, "includesActivityData": bool(acts),
            "moderateIntensityMinutes": mod, "vigorousIntensityMinutes": vig,
            "floorsAscendedInMeters": floors * 3.048, "floorsDescendedInMeters": floors * 2.9,
            "floorsAscended": float(floors), "floorsDescended": float(max(0, floors - rng.randint(0, 3))),
            "intensityMinutesGoal": 150, "userFloorsAscendedGoal": 10,
            "minHeartRate": headline["min_hr"], "maxHeartRate": headline["max_hr"], "restingHeartRate": headline["resting_hr"],
            "lastSevenDaysAvgRestingHeartRate": rhr7, "source": "GARMIN",
            "averageStressLevel": stress_avg if stress_avg is not None else -1, "maxStressLevel": stress_max if stress_max is not None else -1,
            "stressDuration": sum(band.values()), "restStressDuration": band["rest"],
            "activityStressDuration": len([1 for _, v in stress_rows if v == -2]) * 180,
            "uncategorizedStressDuration": len([1 for _, v in stress_rows if v == -1]) * 180,
            "totalStressDuration": len(stress_rows) * 180, "lowStressDuration": band["low"],
            # Garmin leaves these out on some days; the index then counts them from the samples.
            "mediumStressDuration": band["medium"] if i % 5 else None, "highStressDuration": band["high"] if i % 5 else None,
        },
        "heart_rate": {**stamps, "userProfilePK": 1, "calendarDate": ds, "maxHeartRate": headline["max_hr"],
                       "minHeartRate": headline["min_hr"], "restingHeartRate": headline["resting_hr"],
                       "lastSevenDaysAvgRestingHeartRate": rhr7,
                       "heartRateValueDescriptors": [{"index": 0, "key": "timestamp"}, {"index": 1, "key": "heartrate"}],
                       "heartRateValues": hr_values},
        "stress": {**stamps, "userProfilePK": 1, "calendarDate": ds, "maxStressLevel": stress_max if stress_max is not None else -1,
                   "avgStressLevel": stress_avg if stress_avg is not None else -1, "stressChartValueOffset": 1,
                   "stressChartYAxisOrigin": -1,
                   "stressValueDescriptorsDTOList": [{"index": 0, "key": "timestamp"}, {"index": 1, "key": "stressLevel"}],
                   "stressValuesArray": stress_rows,
                   "bodyBatteryValueDescriptorsDTOList": [
                       {"bodyBatteryValueDescriptorIndex": 0, "bodyBatteryValueDescriptorKey": "timestamp"},
                       {"bodyBatteryValueDescriptorIndex": 1, "bodyBatteryValueDescriptorKey": "bodyBatteryStatus"},
                       {"bodyBatteryValueDescriptorIndex": 2, "bodyBatteryValueDescriptorKey": "bodyBatteryLevel"},
                       {"bodyBatteryValueDescriptorIndex": 3, "bodyBatteryValueDescriptorKey": "bodyBatteryVersion"}],
                   "bodyBatteryValuesArray": bb_rows},
        "body_battery": [{"date": ds, "charged": round(charge_total), "drained": round(drain_total), **stamps,
                          "bodyBatteryValuesArray": [[r[0], r[2]] for r in bb_rows[::40]],
                          "bodyBatteryValueDescriptorDTOList": [
                              {"bodyBatteryValueDescriptorIndex": 0, "bodyBatteryValueDescriptorKey": "timestamp"},
                              {"bodyBatteryValueDescriptorIndex": 1, "bodyBatteryValueDescriptorKey": "bodyBatteryLevel"}],
                          "bodyBatteryActivityEvent": [e for e in events if e["eventType"] == "ACTIVITY"],
                          "endOfDayBodyBatteryDynamicFeedbackEvent": {
                              "eventTimestampGmt": _gmt_text(now), "bodyBatteryLevel": "MODERATE",
                              "feedbackShortType": "DAY_RECOVERING_AND_INACTIVE" if not acts else "DAY_STRESSFUL_AND_ACTIVE",
                              "feedbackLongType": "NONE"}}],
        "body_battery_events": [{"event": e, "activityName": None, "activityType": None, "activityId": None,
                                 "averageStress": 18.0} for e in events],
        "steps": buckets,
        "respiration": {**stamps, "userProfilePK": 1, "calendarDate": ds,
                        "lowestRespirationValue": float(min(resp_vals)) if resp_vals else None,
                        "highestRespirationValue": float(max(resp_vals)) if resp_vals else None,
                        "avgWakingRespirationValue": round(rng.gauss(15.4, 0.5), 1),
                        "avgSleepRespirationValue": None, "avgTomorrowSleepRespirationValue": round(rng.gauss(13.8, 0.4), 1),
                        "respirationValueDescriptorsDTOList": [{"index": 0, "key": "timestamp"}, {"index": 1, "key": "respiration"}],
                        "respirationValuesArray": resp_rows, "respirationVersion": 200},
        "spo2": ({"userProfilePK": 1, "calendarDate": ds, "averageSpO2": round(sum(v for _, v in spo2_hours) / len(spo2_hours)),
                  "lowestSpO2": min(v for _, v in spo2_hours), "lastSevenDaysAvgSpO2": 95.0,
                  "latestSpO2": spo2_hours[-1][1], "avgSleepSpO2": round(sum(v for _, v in spo2_hours) / len(spo2_hours)),
                  "spO2HourlyAverages": spo2_hours, "continuousReadingDTOList": None}
                 if spo2_hours else {"userProfilePK": 1, "calendarDate": ds, "averageSpO2": None, "lowestSpO2": None,
                                     "spO2HourlyAverages": None, "continuousReadingDTOList": None}),
        "intensity_minutes": {"userProfilePK": 1, "calendarDate": ds, "weeklyModerate": state["week_mod"],
                              "weeklyVigorous": state["week_vig"], "weeklyTotal": week_total, "weekGoal": 150,
                              "startDayMinutes": week_total - mod - 2 * vig, "endDayMinutes": week_total,
                              "moderateMinutes": None, "vigorousMinutes": None},
        "all_day_events": [],
        "sleep": sleep_doc,
        "naps": [],
        "hrv": ({"userProfilePk": 1, "hrvSummary": {
                    "calendarDate": ds, "weeklyAvg": round(sum(week_hrv) / len(week_hrv)) if len(week_hrv) >= 3 else None,
                    "lastNightAvg": hrv_v, "lastNight5MinHigh": hrv_v + rng.randint(12, 30),
                    "baseline": {"lowUpper": 46, "balancedLow": 50, "balancedUpper": 66, "markerValue": 0.4} if i >= 19 else None,
                    "status": status, "feedbackPhrase": f"HRV_{status}_1", "createTimeStamp": _gmt_text(wake)},
                 "hrvReadings": [{"hrvValue": int(p["value"]), "readingTimeGMT": _gmt_text(datetime(1970, 1, 1) + timedelta(milliseconds=p["startGMT"])),
                                  "readingTimeLocal": _gmt_text(datetime(1970, 1, 1) + timedelta(milliseconds=p["startGMT"]) + off)}
                                 for p in hrv_points]}
                if hrv_ok else {}),
        "resting_hr": {"userProfileId": 1, "statisticsStartDate": ds, "statisticsEndDate": ds,
                       "allMetrics": {"metricsMap": {"WELLNESS_RESTING_HEART_RATE": [{"value": float(round(rest)), "calendarDate": ds}]}}},
        "training_readiness": readiness_list,
        "morning_training_readiness": ready_doc or {},
        "training_status": {"userId": 1,
                            "mostRecentVO2Max": {"generic": {"calendarDate": ds, "vo2MaxPreciseValue": vo2_now, "vo2MaxValue": round(vo2)}}
                            if runs_today else None,
                            "mostRecentTrainingLoadBalance": {"userId": 1, "metricsTrainingLoadBalanceDTOMap": balance} if balance else None,
                            "mostRecentTrainingStatus": {"userId": 1, "latestTrainingStatusData": latest_status} if latest_status else None,
                            "heatAltitudeAcclimationDTO": None},
        "training_load_balance": {"userId": 1, "metricsTrainingLoadBalanceDTOMap": balance, "recordedDevices": None},
        "max_metrics": ([{"userId": 1, "generic": {"calendarDate": ds, "vo2MaxPreciseValue": vo2_now, "vo2MaxValue": round(vo2),
                                                   "fitnessAge": None}, "cycling": None}] if runs_today else []),
        "endurance_score": {"userProfilePK": 1, "startDate": ds, "endDate": ds, "enduranceScoreDTO": {
            "calendarDate": ds, "overallScore": round(4900 + 900 * trend + 3 * state["chronic"]) if i >= 10 else None,
            "classification": 3, "gaugeLowerLimit": 3570, "classificationLowerLimitIntermediate": 5100,
            "classificationLowerLimitTrained": 5800, "classificationLowerLimitWellTrained": 6500,
            "classificationLowerLimitExpert": 7200, "classificationLowerLimitSuperior": 7900,
            "classificationLowerLimitElite": 8600, "gaugeUpperLimit": 10500, "contributors": []}},
        "hill_score": {"userProfilePK": 1, "startDate": ds, "endDate": ds, "hillScoreDTOList": [
            {"calendarDate": ds, "strengthScore": round(48 + 10 * trend) if i >= 10 else None,
             "enduranceScore": round(55 + 8 * trend) if i >= 10 else None,
             "overallScore": round(52 + 9 * trend) if i >= 10 else None, "hillScoreClassificationId": 3,
             "primaryTrainingDevice": True}]},
        "race_predictions": ([{"userId": 1, "calendarDate": ds, "time5K": round(race5k), "time10K": round(race5k * 2.09),
                               "timeHalfMarathon": round(race5k * 4.65), "timeMarathon": round(race5k * 9.8)}]
                             if i >= 30 else []),
        "running_tolerance": [],
        "stamina_curve": {},
        "fitness_age": {"chronologicalAge": 41, "fitnessAge": round(37.8 - 2.2 * trend + rng.gauss(0, 0.15), 1),
                        "achievableFitnessAge": 33.5, "previousFitnessAge": 38.0, "lastUpdated": _gmt_text(wake)},
        "heat_altitude_acclimation": {"calendarDate": ds, "heatAcclimationPercentage": round(_clip(10 + 30 * trend + rng.gauss(0, 3), 0, 100)),
                                      "altitudeAcclimation": 0, "currentAltitude": 120},
        "weigh_ins": {"startDate": ds, "endDate": ds, "dateWeightList": ([
            {"samplePk": 1, "date": _ms(wake), "calendarDate": ds, "weight": weight * 1000, "bmi": round(weight / 1.79 ** 2, 1),
             "bodyFat": round(18.5 - 1.2 * trend + rng.gauss(0, 0.3), 1) if i % 2 else None, "bodyWater": None,
             "boneMass": None, "muscleMass": None, "sourceType": "MANUAL", "timestampGMT": _ms(wake + timedelta(minutes=20)),
             "weightDelta": None}] if weight else []), "totalAverage": {"weight": weight * 1000 if weight else None}},
        "blood_pressure": {"startDate": ds, "endDate": ds, "bloodPressureMeasurements": []},
        "hydration": {"userId": 1, "calendarDate": ds, "valueInML": float(rng.randrange(1400, 2900, 50)) if i % 3 == 0 else None,
                      "goalInML": 2500.0, "sweatLossInML": float(sum(round(a["duration_s"] / 3600 * 600) for a in acts)) or None},
        "health_snapshots": [],
        "lifestyle_logging": {"calendarDate": ds, "dailyLogsReport": []},
    }
    if NEW_WATCH:  # nothing logged in Garmin Connect yet, and too little for Garmin's estimates
        processed["hydration"] = {"userId": 1, "calendarDate": ds, "valueInML": None, "goalInML": 2500.0, "sweatLossInML": None}
        processed["fitness_age"] = {}
        processed["heat_altitude_acclimation"] = {}
    # Odd files a real archive has: an empty sleep record, a stress file of the wrong shape, a
    # day whose HRV summary is null, one file that is not JSON at all.
    if i == 41:
        processed["sleep"] = {}
    if i == 52:  # a day without Body Battery or stress at all
        processed["stress"] = []
        processed["body_battery"] = []
    if i == 66:
        processed["hrv"] = {"hrvSummary": None, "hrvReadings": None}
    if i == 88:
        processed["training_status"] = "not json {"
    return {**base, "has_data": True, "headline": headline}, processed


# ------------------------------------------------------------------ one activity's files

# The made-up account's heart-rate zones (garmin/account/heart_rate_zones.json): zone floors 1 to 5
# and the maximum, for every sport and a lower set for cycling.
ZONES = {"DEFAULT": ([98, 118, 137, 156, 175], 193), "CYCLING": ([94, 113, 131, 149, 167], 185)}
# The workouts whose files are odd on purpose (ids): no FIT file, only Garmin's chart series
# (details.json); no hr_zones.json (zones worked out from the samples and the account's zones);
# no splits.json (laps from the FIT); a summary.json that is not JSON; a records.csv that is not CSV.
DETAILS_ONLY = 1000029
NO_GARMIN_ZONES = 1000030
FIT_LAPS_ONLY = 1000022
BROKEN_SUMMARY = 1000004
BROKEN_RECORDS = 1000005
# A made-up place for the GPS positions (the open sea near 0 N 0 E, nowhere real).
ORIGIN = (0.01, 0.01)
SEMICIRCLES = 2**31 / 180
# Degrees as the FIT file stores positions (semicircles).
def _semi(deg: float) -> int:
    return int(round(deg * SEMICIRCLES))


RUNNER_KG = 70                 # the made-up runner's weight, for running power
# Made-up gear: (name, make, model, type, uuid). Never a real person's gear.
SHOES = ("Blue trainers", "Madeup", "Road 3", "Shoes", "00000000-0000-4000-8000-000000000001")
TRAIL_SHOES = ("Grippy trail shoes", "Madeup", "Trail 2", "Shoes", "00000000-0000-4000-8000-000000000002")
BIKE = ("Grey road bike", "Madeup", "Road frame", "Bike", "00000000-0000-4000-8000-000000000003")
GEAR = {"running": [SHOES], "trail_running": [TRAIL_SHOES], "road_biking": [BIKE], "indoor_cycling": [BIKE]}
# Power zone floors (watts) of the made-up account: 7 zones on a bike, 5 on foot.
POWER_FLOORS = {"cycling": [0, 128, 174, 208, 243, 278, 347], "running": [0, 190, 225, 255, 285]}
CONDITIONS = ["Partly Cloudy", "Clear", "Mostly Cloudy", "Light Rain", "Fog"]
# The workouts whose FIT time-in-zone messages were derived (the recent ones and one indoor ride);
# without Garmin's time in heart-rate zones (zones from the FIT); without Garmin's power zones
# (power zones from the FIT); without weather; with typed splits only from the FIT; with split
# totals only in summary.json; with sets only from the FIT; and the personal records some set
# (Garmin's type id, value, seconds from the start; type 8 is one the index has no name for).
FIT_ZONES = {1000022, 1000031, 1000032, 1000033, 1000034}
FIT_HR_ZONES_ONLY = 1000031
FIT_POWER_ZONES_ONLY = 1000022
NO_WEATHER = 1000027
FIT_SPLITS_ONLY = 1000034
SUMMARY_SPLIT_TOTALS = 1000028
FIT_SETS_ONLY = 1000030
PERSONAL_RECORDS = {1000034: [(1, 282.4, 120), (3, 1496.0, 60)], 1000033: [(8, 52340.0, 0)]}
# A strength session's sets: (FIT category, FIT exercise name, reps, kg, seconds); a rest of 90 s
# follows each set but the last.
SETS = [("bench_press", "dumbbell_bench_press", 10, 22.5, 40), ("bench_press", "dumbbell_bench_press", 10, 22.5, 42),
        ("squat", "goblet_squat", 12, 20.0, 48), ("squat", "goblet_squat", 12, 20.0, 50),
        ("row", "dumbbell_row", 10, 20.0, 38), ("plank", "plank", None, None, 60)]
# Garmin's and the FIT's names of each kind: (FIT sport, FIT sub-sport)
FIT_SPORT = {"running": ("running", "generic"), "trail_running": ("running", "trail"),
             "road_biking": ("cycling", "road"), "indoor_cycling": ("cycling", "indoor_cycling"),
             "hiking": ("hiking", "generic"), "walking": ("walking", "generic"),
             "strength_training": ("training", "strength_training"), "lap_swimming": ("swimming", "lap_swimming"),
             "other": ("generic", "generic")}


def _zone_of(hr: float, kind: str) -> int:
    floors, _ = ZONES["CYCLING" if "cycl" in kind or "biking" in kind else "DEFAULT"]
    return sum(1 for f in floors if hr >= f)


def make_samples(a: dict) -> list[dict]:
    """The activity second by second as the FIT file records it, in the FIT's units (cadence in
    strides or revolutions per minute, speed in m/s), with a pause of 40 s halfway through runs."""
    if a["type"] == "lap_swimming":
        return _swim_samples(a)
    rng = random.Random(SEED * 7 + a["id"])
    kind = a["type"]
    start = datetime.fromisoformat(a["start_utc"])
    total = int(a["elapsed_s"])
    foot = kind in ("running", "trail_running", "hiking", "walking")
    moving_speed = (a["distance_m"] or 0) / a["moving_s"] if a["distance_m"] else 0.0
    gps = bool(a["distance_m"]) and kind != "indoor_cycling"
    pause = range(total // 2, total // 2 + 40) if kind in ("running", "trail_running") else range(0)
    avg_hr = a["avg_hr"]
    out, dist, alt, hr = [], 0.0, rng.uniform(80, 400), (avg_hr or 120) - 35
    heading = rng.uniform(0, 6.28)
    lat, lon = ORIGIN
    climb = (a["ascent_m"] or 0) / max(total, 1)
    # Running dynamics and running power (a run's chest strap and the watch), from their own random
    # stream so the other measures stay as they are.
    drng = random.Random(SEED * 13 + a["id"])
    for t in range(total):
        if t in pause:
            continue
        warm = min(1.0, t / 480)
        target = (avg_hr or 120) - 12 + 18 * warm + 6 * ((t // 300) % 2) + rng.gauss(0, 1.5)
        hr += (target - hr) * 0.08
        speed = max(0.0, moving_speed * (0.85 + 0.15 * warm) * (1 + rng.gauss(0, 0.04))) if moving_speed else None
        if speed is not None:
            dist += speed
            heading += rng.gauss(0, 0.05)
            lat += speed * 0.000009 * (1 if (t // 600) % 2 == 0 else -1)
            lon += speed * 0.000009 * 0.5
        alt += climb * (1 if (t // 900) % 2 == 0 else -0.9) * 2 + rng.gauss(0, 0.05)
        row = {"timestamp": (start + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00"}
        if gps:
            row["position_lat"] = int(lat * SEMICIRCLES)
            row["position_long"] = int(lon * SEMICIRCLES)
        if speed is not None:
            row["distance"] = round(dist, 2)
            row["enhanced_speed"] = round(speed, 3)
        if kind not in ("indoor_cycling", "strength_training", "other"):
            row["enhanced_altitude"] = round(alt, 1)
        if avg_hr is not None:
            row["heart_rate"] = int(round(hr))
        if a["avg_cadence"] is not None:
            cad = a["avg_cadence"] * (0.5 if foot else 1) + rng.gauss(0, 1.2)
            row["cadence"] = int(cad)
            if foot:
                row["fractional_cadence"] = 0.5 if cad - int(cad) >= 0.5 else 0.0
        elif foot:
            cad = (172 if "running" in kind else 112) / 2 + rng.gauss(0, 1)
            row["cadence"], row["fractional_cadence"] = int(cad), 0.0
        if a["avg_power"] is not None:
            row["power"] = max(0, int(round(a["avg_power"] * (0.8 + 0.4 * ((t // 120) % 2)) + rng.gauss(0, 15))))
        if kind == "running" and speed and row.get("cadence"):
            steps = (row["cadence"] + row.get("fractional_cadence", 0.0)) * 2  # per minute
            step_mm = speed / (steps / 60) * 1000
            vo_mm = 82 + drng.gauss(0, 2.5)
            row["power"] = int(round(RUNNER_KG * 1.04 * speed + drng.gauss(0, 8)))
            row["stance_time"] = round(300 - 15 * speed + drng.gauss(0, 4), 1)         # ms
            row["stance_time_balance"] = round(49.6 + drng.gauss(0, 0.4), 2)          # % left foot
            row["vertical_oscillation"] = round(vo_mm, 1)                            # mm
            row["vertical_ratio"] = round(vo_mm / step_mm * 100, 2)                  # %
            row["step_length"] = round(step_mm, 1)                                   # mm
        row["temperature"] = 24 if kind in ("indoor_cycling", "strength_training", "other") else 9 + (t // 1200)
        out.append(row)
    return out


def _swim_samples(a: dict) -> list[dict]:
    """A pool swim second by second: no position or altitude; speed while swimming each length and
    0 at the wall between intervals; heart rate from the wrist, which loses the beat now and then
    under water (gaps of 15 s to a minute and a half)."""
    rng = random.Random(SEED * 7 + a["id"])
    start = datetime.fromisoformat(a["start_utc"])
    out, t, dist, hr = [], 0, 0.0, a["avg_hr"] - 30.0
    lost_until = -1
    for i, (metres, rest) in enumerate(SWIM_SET):
        for _ in range(metres // POOL_M):
            secs = max(24, int(round(29 + rng.gauss(0, 1.3) + (3 if i == 0 else 0))))
            for _ in range(secs):
                hr += (a["avg_hr"] + 6 + 0.25 * i - hr) * 0.05 + rng.gauss(0, 0.8)
                dist += POOL_M / secs
                if lost_until < t and rng.random() < 0.006:
                    lost_until = t + rng.randrange(15, 90)
                row = {"timestamp": (start + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00",
                       "distance": round(dist, 2), "enhanced_speed": round(POOL_M / secs, 3)}
                if t > lost_until:
                    row["heart_rate"] = int(round(hr))
                row["temperature"] = 28
                out.append(row)
                t += 1
        for _ in range(rest):
            hr += (a["avg_hr"] - 22 - hr) * 0.06
            row = {"timestamp": (start + timedelta(seconds=t)).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00",
                   "distance": round(dist, 2), "enhanced_speed": 0.0}
            if t > lost_until:
                row["heart_rate"] = int(round(hr))
            row["temperature"] = 28
            out.append(row)
            t += 1
    return out


def _csv(rows: list[dict]) -> str:
    cols: list[str] = []
    for r in rows:
        cols += [k for k in r if k not in cols]
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue()


def _laps(a: dict, samples: list[dict]) -> list[list[dict]]:
    """The samples of each lap: every kilometre on foot, every 10 km on a bike, three sets of
    strength (with a rest between), and one lap otherwise."""
    if not samples:
        return []
    if a["type"] == "strength_training":
        n = len(samples)
        return [samples[: n // 3], samples[n // 3: n // 3 + 120], samples[n // 3 + 120:]]
    if a["type"] == "lap_swimming":  # each interval, and each rest at the wall, is a lap
        laps: list[list[dict]] = []
        for r in samples:
            if laps and bool(laps[-1][-1]["enhanced_speed"]) == bool(r["enhanced_speed"]):
                laps[-1].append(r)
            else:
                laps.append([r])
        return laps
    step = {"road_biking": 10000.0}.get(a["type"], 1000.0) if samples[0].get("distance") is not None else None
    if step is None:
        return [samples]
    laps, cur, edge = [], [], step
    for r in samples:
        cur.append(r)
        if r["distance"] >= edge:
            laps.append(cur)
            cur, edge = [], edge + step
    if cur:
        laps.append(cur)
    return laps


def _lap_type(a: dict, i: int, n: int) -> str:
    if a["type"] == "strength_training":
        return "REST" if i == 1 else "ACTIVE"
    if a["type"] == "lap_swimming":
        return "REST" if i % 2 else "ACTIVE"
    if a["id"] == 1000032 and n > 2:
        return "WARMUP" if i == 0 else "COOLDOWN" if i == n - 1 else "INTERVAL"
    return "ACTIVE"


def activity_files(a: dict) -> dict[str, object]:
    """The files sync keeps for one workout (relative to its folder), made from its samples."""
    rng = random.Random(SEED * 11 + a["id"])
    kind = a["type"]
    samples = make_samples(a)
    start = datetime.fromisoformat(a["start_utc"])
    foot = kind in ("running", "trail_running", "hiking", "walking")
    sport, sub = FIT_SPORT[kind]
    files: dict[str, object] = {}

    def stamp(row: dict) -> datetime:
        return datetime.fromisoformat(row["timestamp"][:19])

    def avg(rows, key):
        v = [r[key] for r in rows if r.get(key) is not None]
        return round(sum(v) / len(v), 1) if v else None

    def top(rows, key):
        v = [r[key] for r in rows if r.get(key) is not None]
        return max(v) if v else None

    def spm(v):  # the FIT's cadence as Garmin shows it: steps per minute on foot
        return None if v is None else round(v * 2, 1) if foot else v

    speeds = [r["enhanced_speed"] for r in samples if r.get("enhanced_speed") is not None]
    hrs = [r["heart_rate"] for r in samples if r.get("heart_rate") is not None]
    alts = [r["enhanced_altitude"] for r in samples if r.get("enhanced_altitude") is not None]
    temps = [r["temperature"] for r in samples]
    feel = [None, 50, 75, 25, 100][a["id"] % 5] if a["id"] % 3 else None
    summary_dto = {
        "startTimeLocal": a["start_local"].replace(" ", "T") + ".0", "startTimeGMT": a["start_utc"].replace(" ", "T") + ".0",
        "distance": a["distance_m"], "duration": a["duration_s"], "movingDuration": a["moving_s"],
        "elapsedDuration": a["elapsed_s"], "elevationGain": a["ascent_m"], "elevationLoss": a["descent_m"],
        "maxElevation": max(alts) if alts else None, "minElevation": min(alts) if alts else None,
        "averageSpeed": a["avg_speed_mps"], "averageMovingSpeed": round(sum(speeds) / len(speeds), 3) if speeds else None,
        "maxSpeed": max(speeds) if speeds else None, "calories": a["calories"],
        "averageHR": a["avg_hr"], "maxHR": a["max_hr"], "minHR": min(hrs) if hrs else None,
        "averagePower": a["avg_power"], "maxPower": top(samples, "power"),
        "normalizedPower": round(a["avg_power"] * 1.06) if a["avg_power"] else None,
        "averageTemperature": round(sum(temps) / len(temps), 1) if temps else None,
        "minTemperature": min(temps) if temps else None, "maxTemperature": max(temps) if temps else None,
        "trainingEffect": a["aerobic_te"], "anaerobicTrainingEffect": a["anaerobic_te"],
        "aerobicTrainingEffectMessage": "IMPROVING_AEROBIC_BASE_8" if a["aerobic_te"] else None,
        "anaerobicTrainingEffectMessage": "NO_ANAEROBIC_BENEFIT_0" if a["anaerobic_te"] is not None else None,
        "trainingEffectLabel": a["te_label"], "activityTrainingLoad": a["training_load"],
        "directWorkoutFeel": feel, "directWorkoutRpe": (a["id"] % 7 + 3) * 10 if feel is not None else None,
        "moderateIntensityMinutes": int(a["moving_s"] // 120), "vigorousIntensityMinutes": int(a["moving_s"] // 300),
        "differenceBodyBattery": -rng.randint(5, 20), "waterEstimated": round(a["duration_s"] / 60 * 9),
    }
    fixes = [r for r in samples if "position_lat" in r]
    if fixes:  # Garmin gives the start and end point in degrees
        summary_dto.update(startLatitude=fixes[0]["position_lat"] / SEMICIRCLES,
                           startLongitude=fixes[0]["position_long"] / SEMICIRCLES,
                           endLatitude=fixes[-1]["position_lat"] / SEMICIRCLES,
                           endLongitude=fixes[-1]["position_long"] / SEMICIRCLES)
    summary_dto.update(_garmin_dynamics(samples))
    if foot:
        summary_dto["steps"] = int(sum((r.get("cadence") or 0) * 2 for r in samples) / 60)
        summary_dto["averageRunCadence"] = a["avg_cadence"]
        summary_dto["maxRunCadence"] = spm(top(samples, "cadence"))
    elif a["avg_cadence"] is not None:
        summary_dto["averageBikeCadence"] = a["avg_cadence"]
        summary_dto["maxBikeCadence"] = top(samples, "cadence")
    files["processed/summary.json"] = {
        "activityId": a["id"], "activityName": a["name"],
        "activityTypeDTO": {"typeKey": kind, "parentTypeId": a["parent_type"]},
        "eventTypeDTO": {"typeKey": "uncategorized"}, "locationName": None, "summaryDTO": summary_dto}

    # Time in zones as Garmin works it out (one second per sample).
    floors, _ = ZONES["CYCLING" if sport == "cycling" else "DEFAULT"]
    secs = [0] * 5
    for h in hrs:
        z = _zone_of(h, kind)
        if z:
            secs[z - 1] += 1
    files["processed/hr_zones.json"] = [{"zoneNumber": z + 1, "secsInZone": float(secs[z]), "zoneLowBoundary": floors[z]}
                                        for z in range(5)] if hrs else []

    laps = _laps(a, samples)
    lap_dtos, fit_laps = [], []
    for i, rows in enumerate(laps):
        if not rows:
            continue
        t0, t1 = stamp(rows[0]), stamp(rows[-1]) + timedelta(seconds=1)
        d0 = rows[0].get("distance")
        dist = round(rows[-1]["distance"] - d0 + (rows[0].get("enhanced_speed") or 0), 1) if d0 is not None else None
        alt = [r["enhanced_altitude"] for r in rows if "enhanced_altitude" in r]
        gain = round(sum(max(0.0, b - a_) for a_, b in zip(alt, alt[1:])), 1) if alt else None
        loss = round(sum(max(0.0, a_ - b) for a_, b in zip(alt, alt[1:])), 1) if alt else None
        lap_type = _lap_type(a, i, len(laps))
        lap_dtos.append({
            "lapIndex": i + 1, "startTimeGMT": t0.strftime("%Y-%m-%dT%H:%M:%S") + ".0",
            "duration": float(len(rows)), "elapsedDuration": (t1 - t0).total_seconds(), "distance": dist,
            "averageHR": avg(rows, "heart_rate"), "maxHR": top(rows, "heart_rate"),
            "averageSpeed": round(dist / len(rows), 3) if dist else None, "maxSpeed": top(rows, "enhanced_speed"),
            "averagePower": avg(rows, "power"), "maxPower": top(rows, "power"),
            "averageRunCadence" if foot else "averageBikeCadence": spm(avg(rows, "cadence")),
            "elevationGain": gain, "elevationLoss": loss, "calories": round(len(rows) / 60 * 10),
            "intensityType": lap_type, "latitude": ORIGIN[0], "longitude": ORIGIN[1], **_garmin_dynamics(rows)})
        fit_laps.append({
            "timestamp": rows[-1]["timestamp"], "start_time": rows[0]["timestamp"],
            "total_elapsed_time": (t1 - t0).total_seconds(), "total_timer_time": float(len(rows)),
            "total_distance": dist, "avg_heart_rate": int(avg(rows, "heart_rate") or 0) or None,
            "max_heart_rate": top(rows, "heart_rate"), "avg_power": int(avg(rows, "power") or 0) or None,
            "avg_cadence": int(avg(rows, "cadence") or 0) or None, "total_ascent": int(gain) if gain is not None else None,
            "total_descent": int(loss) if loss is not None else None, "intensity": lap_type.lower(),
            "lap_trigger": "distance" if d0 is not None else "manual", **_fit_dynamics(rows)})
    files["processed/splits.json"] = {"activityId": a["id"], "lapDTOs": lap_dtos}
    session = {"sport": sport, "sub_sport": sub, "total_elapsed_time": a["elapsed_s"], "total_timer_time": a["duration_s"],
               "total_distance": a["distance_m"], "avg_heart_rate": a["avg_hr"], "max_heart_rate": a["max_hr"],
               "max_speed": max(speeds) if speeds else None, "avg_power": a["avg_power"],
               "max_power": top(samples, "power"), "avg_temperature": summary_dto["averageTemperature"],
               "total_training_effect": a["aerobic_te"], **_fit_dynamics(samples)}
    if fixes:
        lats, lons = [r["position_lat"] for r in fixes], [r["position_long"] for r in fixes]
        session.update(start_position_lat=lats[0], start_position_long=lons[0], end_position_lat=lats[-1],
                       end_position_long=lons[-1], nec_lat=max(lats), nec_long=max(lons), swc_lat=min(lats),
                       swc_long=min(lons))
    files.update(_garmin_extras(a, samples, laps, start))

    if a["id"] == DETAILS_ONLY:  # no FIT file: Garmin's chart series only, every 5 seconds
        keys = ["directTimestamp", "sumElapsedDuration", "directHeartRate", "directSpeed", "directElevation",
                "sumDistance", "directDoubleCadence", "directLatitude", "directLongitude"]
        rows = []
        for r in samples[::5]:
            t = stamp(r)
            rows.append({"metrics": [_ms(t), (t - start).total_seconds(), r.get("heart_rate"), r.get("enhanced_speed"),
                                     r.get("enhanced_altitude"), r.get("distance"),
                                     spm((r.get("cadence") or 0) + r.get("fractional_cadence", 0.0)),
                                     r["position_lat"] / SEMICIRCLES if "position_lat" in r else None,
                                     r["position_long"] / SEMICIRCLES if "position_long" in r else None]})
        files["processed/details.json"] = {"activityId": a["id"], "measurementCount": len(keys),
                                           "metricDescriptors": [{"metricsIndex": i, "key": k} for i, k in enumerate(keys)],
                                           "activityDetailMetrics": rows, "detailsAvailable": True}
        return files
    files["raw/" + f"{a['id']}_ACTIVITY.fit"] = ""
    files["derived/records.csv"] = _csv(samples)
    files["derived/laps.csv"] = _csv(fit_laps)
    files["derived/session.json"] = [session]
    files.update(_fit_extras(a, samples, laps, start))
    if a["id"] == NO_GARMIN_ZONES:
        del files["processed/hr_zones.json"]
    if a["id"] == FIT_LAPS_ONLY:
        del files["processed/splits.json"]
    if a["id"] == BROKEN_SUMMARY:
        files["processed/summary.json"] = "not json {"
    if a["id"] == BROKEN_RECORDS:
        files["derived/records.csv"] = "\x00\x01 not, a\nrecords file"
    if a["id"] == FIT_HR_ZONES_ONLY:
        del files["processed/hr_zones.json"]
    if a["id"] == FIT_POWER_ZONES_ONLY:
        files.pop("processed/power_zones.json", None)
    if a["id"] == FIT_SPLITS_ONLY:
        del files["processed/typed_splits.json"], files["processed/split_summaries.json"]
    if a["id"] == SUMMARY_SPLIT_TOTALS:  # the totals only inside summary.json, as get_activity also gives them
        totals = files.pop("processed/split_summaries.json")["splitSummaries"]
        files["processed/summary.json"]["splitSummaries"] = totals
    return files


# ------------------------------------------------------------------ the rest of a workout's files

def _mean(rows: list[dict], key: str) -> float | None:
    v = [r[key] for r in rows if r.get(key) is not None]
    return sum(v) / len(v) if v else None


def _garmin_dynamics(rows: list[dict]) -> dict:
    """Running dynamics averages as Garmin's JSON gives them (ms, %, cm, %, cm)."""
    if _mean(rows, "stance_time") is None:
        return {}
    return {"groundContactTime": round(_mean(rows, "stance_time"), 1),
            "groundContactBalanceLeft": round(_mean(rows, "stance_time_balance"), 2),
            "verticalOscillation": round(_mean(rows, "vertical_oscillation") / 10, 2),
            "verticalRatio": round(_mean(rows, "vertical_ratio"), 2),
            "strideLength": round(_mean(rows, "step_length") / 10, 2)}


def _fit_dynamics(rows: list[dict]) -> dict:
    """Running dynamics averages as a FIT lap or session holds them (ms, %, mm, %, mm)."""
    if _mean(rows, "stance_time") is None:
        return {}
    return {f"avg_{k}": round(_mean(rows, k), 1) for k in
            ("stance_time", "stance_time_balance", "vertical_oscillation", "vertical_ratio", "step_length")}


def _stamp(row: dict) -> datetime:
    return datetime.fromisoformat(row["timestamp"][:19])


def _power_floors(a: dict) -> list[int] | None:
    return POWER_FLOORS["cycling" if a["type"] in ("road_biking", "indoor_cycling") else "running"] \
        if a["type"] in ("road_biking", "indoor_cycling", "running") else None


def _seconds_in(values: list[float], floors: list[int]) -> list[int]:
    secs = [0] * len(floors)
    for v in values:
        z = sum(1 for f in floors if v >= f)
        if z:
            secs[z - 1] += 1
    return secs


def _segments(a: dict, samples: list[dict], laps: list[list[dict]]) -> list[tuple[str, list[dict]]]:
    """Garmin's typed splits of a run: warm-up, intervals and cool-down for the interval session;
    run, stand (the pause halfway) and run again for the others."""
    if a["type"] not in ("running", "trail_running") or not samples:
        return []
    if a["id"] == 1000032 and len(laps) > 2:
        return [("INTERVAL_" + _lap_type(a, i, len(laps)).replace("INTERVAL", "ACTIVE"), rows)
                for i, rows in enumerate(laps) if rows]
    gap = next((i for i in range(1, len(samples)) if (_stamp(samples[i]) - _stamp(samples[i - 1])).seconds > 1), None)
    if gap is None:
        return [("RWD_RUN", samples)]
    stand = {"timestamp": (_stamp(samples[gap - 1]) + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S") + "+00:00",
             "distance": samples[gap - 1].get("distance"), "stand_s": (_stamp(samples[gap]) - _stamp(samples[gap - 1])).seconds - 1}
    return [("RWD_RUN", samples[:gap]), ("RWD_STAND", [stand]), ("RWD_RUN", samples[gap:])]


def _segment_numbers(kind: str, rows: list[dict]) -> dict:
    secs = rows[0].get("stand_s") or len(rows)
    d0, d1 = rows[0].get("distance"), rows[-1].get("distance")
    dist = round(d1 - d0, 1) if d0 is not None and d1 is not None and len(rows) > 1 else 0.0
    hr = _mean(rows, "heart_rate")
    return {"duration": float(secs), "movingDuration": 0.0 if kind == "RWD_STAND" else float(secs), "distance": dist,
            "averageHR": round(hr, 1) if hr else None,
            "averageSpeed": round(dist / secs, 3) if dist else 0.0, "calories": round(secs / 60 * 10)}


def _garmin_extras(a: dict, samples: list[dict], laps: list[list[dict]], start: datetime) -> dict[str, object]:
    """Garmin's weather, gear, power zones, typed splits and their totals, exercise sets and
    personal records for one workout, where Garmin has them."""
    rng = random.Random(SEED * 17 + a["id"])
    kind, files = a["type"], {}
    if kind not in ("indoor_cycling", "strength_training", "lap_swimming", "other") and a["id"] != NO_WEATHER:
        temp_c = (_mean(samples, "temperature") or 10) + rng.uniform(-1.5, 1.5)
        wind = rng.uniform(2, 14)
        direction = rng.randrange(0, 360, 10)
        files["processed/weather.json"] = {
            "issueDate": start.strftime("%Y-%m-%dT%H:00:00.000+0000"), "temp": round(temp_c * 9 / 5 + 32),
            "apparentTemp": round((temp_c - wind / 6) * 9 / 5 + 32), "dewPoint": round((temp_c - 4) * 9 / 5 + 32),
            "relativeHumidity": rng.randrange(55, 95), "windDirection": direction,
            "windDirectionCompassPoint": ["n", "ne", "e", "se", "s", "sw", "w", "nw"][round(direction / 45) % 8],
            "windSpeed": round(wind), "windGust": round(wind * 1.6) if wind > 9 else None,
            "weatherTypeDTO": {"weatherTypeId": None, "desc": rng.choice(CONDITIONS), "image": None}}
    if kind in GEAR:
        files["processed/gear.json"] = [{"gearPk": 1, "uuid": uuid, "gearMakeName": make, "gearModelName": model,
                                         "gearTypeName": gtype, "gearStatusName": "active", "displayName": name,
                                         "customMakeModel": "", "dateBegin": "2025-09-01T00:00:00.0",
                                         "dateEnd": None, "maximumMeters": 800000.0 if gtype == "Shoes" else 0.0}
                                        for name, make, model, gtype, uuid in GEAR[kind]]
    floors = _power_floors(a)
    watts = [r["power"] for r in samples if r.get("power") is not None]
    if floors and watts:
        files["processed/power_zones.json"] = [{"zoneNumber": z + 1, "secsInZone": float(s), "zoneLowBoundary": floors[z]}
                                               for z, s in enumerate(_seconds_in(watts, floors))]
    segments = _segments(a, samples, laps)
    if segments:
        splits, totals = [], {}
        for kind_key, rows in segments:
            numbers = _segment_numbers(kind_key, rows)
            splits.append({"type": kind_key, "startTimeGMT": _stamp(rows[0]).strftime("%Y-%m-%dT%H:%M:%S") + ".0",
                           **numbers})
            tot = totals.setdefault(kind_key, {"splitType": kind_key, "noOfSplits": 0, "duration": 0.0,
                                               "movingDuration": 0.0, "distance": 0.0, "calories": 0})
            tot["noOfSplits"] += 1
            for k in ("duration", "movingDuration", "distance", "calories"):
                tot[k] = round(tot[k] + numbers[k], 1)
        files["processed/typed_splits.json"] = {"activityId": a["id"], "splits": splits}
        files["processed/split_summaries.json"] = {"activityId": a["id"], "splitSummaries": list(totals.values())}
    if kind == "strength_training" and a["id"] != FIT_SETS_ONLY:
        files["processed/exercise_sets.json"] = {"activityId": a["id"], "exerciseSets": [
            {"exercises": [{"probability": 97.5, "category": c.upper(), "name": n.upper()}] if c else [],
             "duration": float(secs), "repetitionCount": reps, "weight": kg * 1000 if kg is not None else None,
             "setType": set_type, "startTime": t.strftime("%Y-%m-%dT%H:%M:%S") + ".0", "messageIndex": i}
            for i, (c, n, reps, kg, secs, set_type, t) in enumerate(_set_list(start))]}
    if a["id"] in PERSONAL_RECORDS:
        files["processed/personal_records.json"] = [
            {"id": i + 1, "typeId": type_id, "status": "ACCEPTED", "activityId": a["id"], "activityType": kind,
             "value": value, "prStartTimeGmt": int((start + timedelta(seconds=at) - datetime(1970, 1, 1)).total_seconds()) * 1000}
            for i, (type_id, value, at) in enumerate(PERSONAL_RECORDS[a["id"]])]
    return files


def _set_list(start: datetime) -> list[tuple]:
    """The sets of a strength session with the rests between them:
    (category, name, reps, kg, seconds, ACTIVE or REST, start time as naive UTC)."""
    out, t = [], start + timedelta(seconds=300)
    for i, (category, name, reps, kg, secs) in enumerate(SETS):
        out.append((category, name, reps, kg, secs, "ACTIVE", t))
        t += timedelta(seconds=secs)
        if i + 1 < len(SETS):
            out.append((None, None, None, None, 90, "REST", t))
            t += timedelta(seconds=90)
    return out


def _fit_extras(a: dict, samples: list[dict], laps: list[list[dict]], start: datetime) -> dict[str, object]:
    """The FIT messages fit.derive_activity keeps as JSON beside records.csv: time in zones (for
    the workouts in FIT_ZONES), typed splits and their totals (for FIT_SPLITS_ONLY, instead of
    Garmin's), and the sets of FIT_SETS_ONLY."""
    from garmin_fit_sdk import Profile
    files: dict[str, object] = {}
    iso = lambda t: t.strftime("%Y-%m-%d %H:%M:%S") + "+00:00"  # noqa: E731  (json.dumps(default=str) of a datetime)
    if a["id"] in FIT_ZONES:
        floors, top = ZONES["CYCLING" if "cycl" in a["type"] or "biking" in a["type"] else "DEFAULT"]
        hrs = [r["heart_rate"] for r in samples if r.get("heart_rate") is not None]
        below = sum(1 for h in hrs if h < floors[0])
        tiz = {"timestamp": iso(_stamp(samples[-1])), "reference_mesg": "session", "reference_index": 0,
               "time_in_hr_zone": [float(below), *map(float, _seconds_in(hrs, floors))],
               "hr_zone_high_boundary": [f - 1 for f in floors] + [top], "hr_calc_type": "percent_max_hr",
               "max_heart_rate": top}
        pfloors = _power_floors(a)
        watts = [r["power"] for r in samples if r.get("power") is not None]
        if pfloors and watts:
            tiz["time_in_power_zone"] = [0.0, *map(float, _seconds_in(watts, pfloors))]
            tiz["power_zone_high_boundary"] = [0] + [f - 1 for f in pfloors[1:]] + [2000]
        lap_tiz = {**tiz, "reference_mesg": "lap"}
        files["derived/time_in_zone.json"] = [lap_tiz, tiz]
    if a["id"] == FIT_SPLITS_ONLY:
        segs = _segments(a, samples, laps)
        fit_splits, totals = [], {}
        for i, (kind_key, rows) in enumerate(segs):
            n = _segment_numbers(kind_key, rows)
            fit_splits.append({"message_index": i, "split_type": kind_key.lower(), "start_time": iso(_stamp(rows[0])),
                               "total_elapsed_time": n["duration"], "total_timer_time": n["duration"],
                               "total_moving_time": n["movingDuration"], "total_distance": n["distance"],
                               "avg_heart_rate": int(n["averageHR"]) if n["averageHR"] else None,
                               "avg_speed": n["averageSpeed"], "total_calories": n["calories"]})
            tot = totals.setdefault(kind_key, {"message_index": len(totals), "split_type": kind_key.lower(),
                                               "num_splits": 0, "total_timer_time": 0.0, "total_distance": 0.0})
            tot["num_splits"] += 1
            tot["total_timer_time"] += n["duration"]
            tot["total_distance"] = round(tot["total_distance"] + n["distance"], 1)
        files["derived/splits.json"] = fit_splits
        files["derived/split_summaries.json"] = list(totals.values())
    if a["id"] == FIT_SETS_ONLY:
        names = {cat: {v: k for k, v in Profile["types"][f"{cat}_exercise_name"].items()} for cat, *_ in SETS}
        files["derived/sets.json"] = [
            {"timestamp": iso(t + timedelta(seconds=secs)), "duration": float(secs), "repetitions": reps,
             "weight": kg, "set_type": set_type.lower(), "start_time": iso(t),
             **({"category": [c], "category_subtype": [names[c][n]]} if c else {}), "message_index": i}
            for i, (c, n, reps, kg, secs, set_type, t) in enumerate(_set_list(start))]
    return files


def write_archive(root: Path) -> None:
    rng = random.Random(SEED)
    plan = plan_activities(rng)
    days_dir = root / "garmin" / "days"
    _write(root / "garmin" / "account" / "heart_rate_zones.json",
           [{"trainingMethod": "HR_MAX", "sport": sport, "maxHeartRateUsed": top,
             **{f"zone{z + 1}Floor": f for z, f in enumerate(floors)}} for sport, (floors, top) in ZONES.items()])
    n = 0
    vo2 = 48.2
    prev_load = 0.0
    state = {"bb_evening": 30, "goal": 8000, "week_mod": 0, "week_vig": 0, "acute": 140.0, "chronic": 140.0,
             "rhr": [], "hrv": [], "sleep": [], "week_steps": []}
    for i in range(DAYS):
        d = START + timedelta(days=i)
        if i in MISSING:
            continue
        ddir = days_dir / d.strftime("%Y") / d.isoformat()
        acts = []
        for kind in plan.get(i, []):
            n += 1
            if kind in ("running", "trail_running"):
                vo2 = min(53.0, vo2 + rng.uniform(-0.1, 0.25))
            acts.append(make_activity(rng, n, d, kind, vo2))
        for kind in EXTRA.get(i, []) if not NEW_WATCH else []:
            n += 1
            acts.append(make_extra_activity(n, d, kind))
        day, processed = make_day(random.Random(SEED * 1000 + i), i, d, acts, vo2, prev_load, state)
        prev_load = sum((a["training_load"] or 0) for a in acts)
        state["week_steps"].append(day["headline"]["steps"] or 0)
        if d.weekday() == 6:  # Garmin moves the step goal with what you walked that week
            walked = [x for x in state["week_steps"] if x]
            if walked:
                state["goal"] = int(round(state["goal"] * 0.7 + sum(walked) / len(walked) * 0.3, -2))
            state["week_steps"] = []
        names = []
        for a in acts:
            hhmm = a["start_local"][11:16].replace(":", "")
            adir = ddir / "activities" / f"{hhmm}-{a['type']}-{a['id']}"
            names.append(adir.name)
            fetched = datetime.fromisoformat(a["start_local"]) + timedelta(minutes=50)
            manifest = {**a, "date": d.isoformat(), "fetched_at": fetched.isoformat(timespec="seconds") + "+01:00",
                        "complete": True, "sources": {"summary": {"status": "ok"}},
                        "derived": {"records": int(a["elapsed_s"]), "laps": 1}, "layout_version": 1}
            _write(adir / "activity.json", manifest)
            for rel, data in activity_files(a).items():
                _write(adir / rel, data)
        status = {name: {"status": "ok" if data not in (None, [], {}) else "empty"} for name, data in processed.items()}
        day.update(activities=names, sources=status, layout_version=1)
        _write(ddir / "day.json", day)
        for name, data in processed.items():
            _write(ddir / "processed" / f"{name}.json", data if not isinstance(data, str) else data)


def _write(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data, indent=1))


def _index(root: Path) -> None:
    """Run fitdata's own indexer on the fake archive, in a separate process so its settings
    (read once, at import) point only at the temporary folder."""
    env = {**os.environ, "FITDATA_DATA_DIR": str(root), "FITDATA_REMOTE": "",
           "FITDATA_CONFIG": str(root / "no-config.toml"), "FITDATA_INTRADAY_DAYS": str(INTRADAY_DAYS),
           "FITDATA_ACTIVITY_SECONDS_DAYS": str(SECONDS_DAYS)}
    subprocess.run([sys.executable, "-I", "-c", "from fitdata_garmin import index; index.rebuild()"], env=env, check=True)


def build(out: Path, variant: str = "sample") -> Path:
    use(variant)
    with tempfile.TemporaryDirectory(prefix="fitdata-fixture-") as tmp:
        root = Path(tmp) / "data"
        write_archive(root)
        _index(root)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp_out = out.with_name(out.name + ".tmp")
        shutil.copyfile(root / "fitdata.sqlite", tmp_out)
        tmp_out.replace(out)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Write the synthetic sample index used by the dashboards' tests.")
    ap.add_argument("--variant", choices=sorted(VARIANTS), default="sample",
                    help="sample: 120 days with activities and weigh-ins; new-watch: the first 5 days of a new account")
    ap.add_argument("--out", type=Path, help="where to write it (default: fitdata-sample.db, or "
                    "new-watch/fitdata-new-watch.db for the new watch)")
    args = ap.parse_args(argv)
    try:
        path = build(args.out or VARIANTS[args.variant][2], args.variant)
    except (ImportError, subprocess.CalledProcessError) as e:
        print(f"Could not make the sample data, because fitdata's indexer did not run ({e}). "
              "Run this from the fitdata repository folder with: uv run python ui/fixtures/make_fixture.py",
              file=sys.stderr)
        return 1
    print(f"Wrote synthetic sample data ({DAYS} days from {START} to {END}, made-up numbers) to {path}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
