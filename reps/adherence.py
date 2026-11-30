# SSOT owner: rotation schedule (expected day per date, rest-push shifts).
# Consumers: plan slot guess, rotation status, calendar, adherence observation.
"""Rotation adherence: what the rotation prescribed per date vs what happened.

One rotation slot equals one calendar day, the same pricing
sessions_possible_before already uses for cycle length. Pure derivation from
the rotation array plus one stored anchor, no new tables. A rest on a training day pushes the schedule forward from there.
Rest is inferred from the absence of completed training.
"""

import json
from datetime import date, timedelta

from .errors import RepsError

from .constants import load_constants
from .db import conn
from .program import get_rotation, parse_rotation, split_day_order
from .slots import slot_of_session


def is_rest_day(name):
    return name.strip().lower() == "rest"


def parse_anchor(raw, rotation):
    """Validate a stored anchor. Returns (anchor, problem): anchor is None
    when missing or invalid, problem is None when valid. Missing (no row)
    is not a problem, it just disables adherence.

    Accepts the {"date", "index"} dict from the rotation_anchor table or a
    raw JSON string (input-boundary tolerance)."""
    if not raw:
        return None, None
    malformed = (None, "rotation_anchor must be {\"date\": \"YYYY-MM-DD\", \"index\": <int>} "
                       "(anchor the rotation again)")
    try:
        anchor = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return malformed
    if not isinstance(anchor, dict) or not isinstance(anchor.get("date"), str):
        return malformed
    try:
        day = date.fromisoformat(anchor["date"]).isoformat()
    except ValueError:
        return malformed
    index = anchor.get("index")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0:
        return malformed
    if date.fromisoformat(day) > date.today():
        return None, f"rotation_anchor date {day} is in the future"
    if not rotation or index >= len(rotation):
        return None, (f"rotation_anchor index {index} is out of range "
                        f"for the current rotation (anchor the rotation again)")
    return {"date": day, "index": index}, None


def get_anchor(c):
    """Parsed rotation_anchor or None when missing, corrupt, or out of range."""
    row = c.execute("SELECT anchor_date, position FROM rotation_anchor WHERE id = 1").fetchone()
    raw = {"date": row["anchor_date"], "index": row["position"]} if row else None
    anchor, _ = parse_anchor(raw, parse_rotation(c))
    return anchor


def expected_day(rotation, anchor, day_iso, shift=0):
    """Rotation entry prescribed for a date. Pure function of the anchor.

    shift counts rest-push days before it (see schedule_shifts): each
    rest on a training day slides the schedule one day forward from there.
    """
    delta = (date.fromisoformat(day_iso) - date.fromisoformat(anchor["date"])).days
    return rotation[(anchor["index"] + delta - shift) % len(rotation)]


def delays_rotation(day_iso, anchor, expected, trained):
    """An elapsed training slot slides forward if there was no training."""
    return day_iso >= anchor["date"] and not trained and not is_rest_day(expected)


def schedule_shifts(rotation, anchor, trained_by_date, from_iso, to_iso):
    """Rest-push shift per date, replayed from the anchor.

    The shift applies to later dates. A scheduled rest consumes its slot
    even without training.
    """
    shifts: dict = {}
    shift = 0
    day = min(date.fromisoformat(from_iso), date.fromisoformat(anchor["date"]))
    end = date.fromisoformat(to_iso)
    while day <= end:
        iso = day.isoformat()
        if iso >= from_iso:
            shifts[iso] = shift
        if delays_rotation(iso, anchor, expected_day(rotation, anchor, iso, shift),
                           trained_by_date.get(iso)):
            shift += 1
        day += timedelta(days=1)
    return shifts


def trained_exercises(c, day_iso):
    """Distinct exercises in done sessions on a date.

    Done only: an open in-progress workout must not flip the day to done
    before `end`, and rest rows carry no sets. Matches the slot guess, which
    also reads the last done session.
    """
    return {r["exercise"] for r in c.execute(
        "SELECT DISTINCT s.exercise FROM sets s JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date = ? AND w.status = 'done'", (day_iso,)).fetchall()}


def match_day(c, trained, day_map=None, recorded_days=None):
    """Best-matching split day for a trained set. Ties and no-overlap give None.

    A tie means the session is ambiguous, so it resolves to swapped downstream
    instead of crediting one of the tied days as done. One tie rule, owned
    by reps/slots.py. day_map overrides the live split for historical evaluation.
    """
    from .program import parse_active_split_days
    if recorded_days:
        return next(iter(recorded_days)) if len(recorded_days) == 1 else None
    if not trained:
        return None
    match = slot_of_session(list(trained), day_map if day_map is not None else parse_active_split_days(c))
    return match["day"]


def classify_date(c, rotation, anchor, day_iso, day_map=None):
    """One adherence verdict for a date (see rotation status).

    day_map overrides the live split for historical evaluation (observe folds
    program history to the date instead of applying today's split)."""
    trained_map = _trained_by_date(c, min(day_iso, anchor["date"]), day_iso)
    shift = schedule_shifts(rotation, anchor, trained_map, day_iso, day_iso)[day_iso]
    exp = expected_day(rotation, anchor, day_iso, shift)
    trained = trained_map.get(day_iso, set())
    if day_map is None:
        from .program import parse_active_split_days
        day_map = parse_active_split_days(c)
    recorded = _recorded_days_by_date(c, day_iso, day_iso)
    matched = match_day(c, trained, day_map, recorded.get(day_iso))
    return _classify_one(day_iso, exp, trained, matched)


def _classify_one(day_iso, exp, trained, matched):
    """Pure verdict from prefetched facts (no DB). Batch paths prefetch once
    per range instead of paying 3+ queries per date."""
    if trained:
        if is_rest_day(exp):
            status = "extra"
        elif matched is not None and matched.lower() == exp.lower():
            status = "done"
        else:
            status = "swapped"
    else:
        status = "rest_ok"
    return {"date": day_iso, "expected": exp,
            "trained": matched if trained else None, "status": status}


def _trained_by_date(c, from_iso, to_iso):
    """Done-session exercises per date over a range, one query."""
    rows = c.execute(
        "SELECT w.date as day, s.exercise FROM sets s "
        "JOIN workouts w ON w.id = s.workout_id "
        "WHERE w.date >= ? AND w.date <= ? AND w.status = 'done'",
        (from_iso, to_iso)).fetchall()
    out: dict = {}
    for r in rows:
        out.setdefault(r["day"], set()).add(r["exercise"])
    return out


def _recorded_days_by_date(c, from_iso, to_iso):
    days = {}
    for row in c.execute(
        "SELECT date, split_day FROM workouts WHERE date BETWEEN ? AND ? "
        "AND status = 'done' AND split_day IS NOT NULL "
        "AND EXISTS (SELECT 1 FROM sets WHERE workout_id = workouts.id)",
        (from_iso, to_iso),
    ):
        days.setdefault(row["date"], set()).add(row["split_day"])
    return days


def status_range(c, rotation, anchor, from_iso, to_iso):
    """Classify each date after fetching training and the split once."""
    from .program import parse_active_split_days
    trained_map = _trained_by_date(c, min(from_iso, anchor["date"]), to_iso)
    recorded = _recorded_days_by_date(c, from_iso, to_iso)
    shifts = schedule_shifts(rotation, anchor, trained_map, from_iso, to_iso)
    day_map = parse_active_split_days(c)
    out = []
    day = date.fromisoformat(from_iso)
    end = date.fromisoformat(to_iso)
    while day <= end:
        iso = day.isoformat()
        trained = trained_map.get(iso, set())
        matched = match_day(c, trained, day_map, recorded.get(iso))
        out.append(_classify_one(iso, expected_day(rotation, anchor, iso, shifts[iso]),
                                 trained, matched))
        day += timedelta(days=1)
    return out


def drift_days(statuses):
    """Trailing run of non-done days. Rest days count as non-done literally:
    in a sane rotation they break runs on their own, so a long run means
    real deviation, not scheduled rest."""
    run = 0
    for entry in reversed(statuses):
        if entry["status"] == "done":
            break
        run += 1
    return run


def adherence_block(c, window_days=14, *, since=None):
    """Plan's adherence section, or None when anchor or rotation is missing.

    Windows start at the anchor at the earliest: dates before the program
    existed are unscored, never missed.
    """
    rotation = parse_rotation(c)
    anchor = get_anchor(c)
    if not rotation or anchor is None:
        return None
    today = date.today()
    floor = max(anchor["date"], since) if since else anchor["date"]
    start = max((today - timedelta(days=window_days - 1)).isoformat(), floor)
    days = status_range(c, rotation, anchor, start, today.isoformat())
    vol_weeks = load_constants().thresholds.volume_window_weeks
    freq_start = max((today - timedelta(days=vol_weeks * 7 - 1)).isoformat(), floor)
    window = status_range(c, rotation, anchor, freq_start, today.isoformat())
    frequency = {}
    for day in split_day_order("active", c=c):
        expected = [e for e in window if e["expected"].lower() == day.lower()]
        frequency[day] = {"expected": len(expected),
                          "done": sum(1 for e in expected if e["status"] == "done")}
    threshold = load_constants().thresholds.adherence_drift_days
    run = drift_days(days)
    return {"anchor": anchor, "days": days, "frequency": frequency,
            "drift": run >= threshold, "drift_days": run, "drift_threshold": threshold}


def adherence_snapshot(c):
    """Dashboard slice: anchor plus per-date verdicts over the volume window.

    None when anchor or rotation is missing; the worker ignores it either way.
    """
    rotation = parse_rotation(c)
    anchor = get_anchor(c)
    if not rotation or anchor is None:
        return None
    today = date.today()
    span = load_constants().thresholds.volume_window_weeks * 7
    start = max((today - timedelta(days=span - 1)).isoformat(), anchor["date"])
    days = status_range(c, rotation, anchor, start, today.isoformat())
    threshold = load_constants().thresholds.adherence_drift_days
    run = drift_days(days)
    return {"anchor": anchor, "days": days, "drift": run >= threshold,
            "drift_days": run, "drift_threshold": threshold}


def expectation_context(c, rotation, anchor, today_iso, lookback=90):
    """Expected today and the last on-plan training day in the lookback."""
    today = date.fromisoformat(today_iso)
    hist = status_range(c, rotation, anchor,
                        (today - timedelta(days=lookback)).isoformat(), today_iso)
    exp = next((e["expected"] for e in hist if e["date"] == today_iso),
               expected_day(rotation, anchor, today_iso))
    done = [e for e in hist if e["status"] == "done"]
    last = done[-1] if done else None
    return {"day": exp,
            "last_done": {"date": last["date"], "day": last["expected"]} if last else None}


def _anchor_image(row):
    if row is None:
        return {"rotation": None, "anchor_date": None, "position": None}
    return {"rotation": None, "anchor_date": row["anchor_date"], "position": row["position"]}


def _restore_anchor(c, anchor_date, position):
    """Rewrite the anchor from a recorded image (history revert path, no recording)."""
    import sqlite3

    c.execute("DELETE FROM rotation_anchor WHERE id = 1")
    if anchor_date is not None:
        try:
            c.execute("INSERT INTO rotation_anchor (id, anchor_date, position) VALUES (1, ?, ?)",
                      (anchor_date, position))
        except sqlite3.IntegrityError as e:
            raise RepsError(f"anchor restore refused: {e}")


def anchor_rotation(date_str, day, evidence=""):
    """Pin the rotation schedule: on <date> the rotation was at <day>.

    Day resolves to the first matching rotation index (case-insensitive).
    """
    from .history import record_change

    c = conn()
    try:
        on = date.fromisoformat((date_str or "").strip()).isoformat()
    except ValueError:
        raise RepsError("anchor date must be YYYY-MM-DD")
    if date.fromisoformat(on) > date.today():
        raise RepsError("anchor date cannot be in the future")
    rotation = parse_rotation(c)
    if not rotation:
        raise RepsError("no rotation to anchor (set the rotation first)")
    match = next((i for i, d in enumerate(rotation) if d.lower() == (day or "").strip().lower()), None)
    if match is None:
        raise RepsError(f"'{day}' matches no rotation entry")
    anchor = {"date": on, "index": match}
    old = c.execute("SELECT anchor_date, position FROM rotation_anchor WHERE id = 1").fetchone()
    before = _anchor_image(dict(old) if old else None)
    c.execute("INSERT INTO rotation_anchor (id, anchor_date, position) VALUES (1, ?, ?) "
              "ON CONFLICT (id) DO UPDATE SET anchor_date = excluded.anchor_date, "
              "position = excluded.position", (on, match))
    after = {"rotation": None, "anchor_date": on, "position": match}
    change = record_change(c, "rotation", "anchor", before, after, evidence)
    c.commit()
    return {"anchor": anchor, "day": rotation[match], "change_id": change["change_id"]}


def get_rotation_status(from_iso=None, to_iso=None):
    """Adherence verdicts per date over a range (default: last 14 days).

    Entries stop at today: future dates have nothing to classify.
    """
    c = conn()
    rotation = parse_rotation(c)
    anchor = get_anchor(c)
    if not rotation or anchor is None:
        if c.execute("SELECT 1 FROM rotation_anchor WHERE id = 1").fetchone():
            raise RepsError("the rotation schedule anchor is set but invalid")
        raise RepsError("rotation adherence needs a rotation and an anchor")
    today = date.today().isoformat()
    try:
        to_iso = date.fromisoformat(to_iso).isoformat() if to_iso else today
        from_iso = date.fromisoformat(from_iso).isoformat() if from_iso else \
            (date.fromisoformat(to_iso) - timedelta(days=13)).isoformat()
    except ValueError:
        raise RepsError("status dates must be YYYY-MM-DD")
    to_iso = min(to_iso, today)
    if from_iso > to_iso:
        return []
    return status_range(c, rotation, anchor, from_iso, to_iso)
