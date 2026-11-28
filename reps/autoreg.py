from datetime import date

from .errors import RepsError

from .blocks import current_block
from .constants import load_constants
from .db import conn
from .progression import comparable_exposures, exposure_history, mapped_muscles, split_prefixes
from .program import (active_deloads, deload_covers, lift_muscles, mev_floor_warnings, muscles_for_movements,
                      parse_movements, programmed_rotation_volume, get_rotation, rotation_bands, rotation_length_days,
                      read_split, rule_status_rows, slot_rows, split_day_order)
from .trends import is_slipping


def autoreg_permitted(c):
    """True iff an active rule with subject autoreg authorizes the coach pass."""
    return any(r["subject"] == "autoreg" for r in rule_status_rows(c))


def autoreg_active_holds(c, today=None):
    """Unexpired autoreg_holds rows, oldest first."""
    today = today or date.today().isoformat()
    return [dict(r) for r in c.execute(
        "SELECT * FROM autoreg_holds WHERE hold_until >= ? ORDER BY id", (today,)).fetchall()]


def _planned_series(c, history=None, muscles=None, slots=None):
    if history is None:
        block = current_block(c, date.today().isoformat())
        history = exposure_history(c, block["start_date"] if block else None)
    if not history:
        return
    muscles = mapped_muscles(c) if muscles is None else muscles
    slots = slot_rows(c, "active") if slots is None else slots
    deloads = active_deloads(c)
    seen: set[tuple[str, str]] = set()
    for slot, prefix in split_prefixes(slots):
        day = slot["day"]
        for exercise in slot["moves"]:
            key = (day, exercise)
            if key in seen:
                continue
            seen.add(key)
            if exercise in history and not deload_covers(deloads, exercise, {day: [exercise]}):
                yield day, exercise, comparable_exposures(history[exercise], exercise, day, prefix, muscles)


def _miss_streaks(series):
    out = []
    for day, exercise, exposures in series:
        streak = 0
        for exposure in reversed(exposures):
            if not exposure.target or exposure.target["verdict"] != "miss":
                break
            streak += 1
        if streak >= 2:
            out.append((exposures[-1].workout_id, {"day": day, "exercise": exercise, "streak": streak}))
    return [item for _, item in sorted(out, key=lambda pair: pair[0], reverse=True)]


def _drop_watch(series):
    t = load_constants().thresholds.model_dump()
    out = []
    for day, exercise, exposures in series:
        daily_tops: dict[str, float] = {}
        for exposure in exposures:
            top = exposure.top["e1rm"]
            daily_tops[exposure.date] = max(top, daily_tops.get(exposure.date, top))
        hit = is_slipping(list(daily_tops.values()), t)
        if hit:
            out.append((exposures[-1].workout_id, {"day": day, "exercise": exercise, "drops_pct": hit["drops_pct"]}))
    return [item for _, item in sorted(out, key=lambda pair: (pair[1]["exercise"], -pair[0]))]


def _per_lift(signals):
    """Project the most recent signal for each lift into the dashboard summary."""
    by_lift = {}
    for signal in signals:
        by_lift.setdefault(signal["exercise"], {k: v for k, v in signal.items() if k != "day"})
    return list(by_lift.values())


def autoreg_miss_streaks(c):
    return _per_lift(_miss_streaks(_planned_series(c)))


def autoreg_drop_watch(c):
    return _per_lift(_drop_watch(_planned_series(c)))


def autoreg_grouped(c, flagged):
    """Flagged lifts sharing a muscle with 2+ members each, via lift_muscle."""
    groups: dict = {}
    for ex in flagged:
        for mu in lift_muscles(c, ex) or []:
            groups.setdefault(mu, set()).add(ex)
    return {mu: sorted(members) for mu, members in sorted(groups.items()) if len(members) >= 2}


def autoreg_block(c, *, history=None, muscles=None, slots=None, include_day=False):
    """Fresh autoreg signal bundle for plan."""
    series = list(_planned_series(c, history, muscles, slots))
    miss = _miss_streaks(series)
    drop = _drop_watch(series)
    if not include_day:
        miss = _per_lift(miss)
        drop = _per_lift(drop)
    flagged = sorted({m["exercise"] for m in miss} | {d["exercise"] for d in drop})
    return {"permitted": autoreg_permitted(c),
            "holds": autoreg_active_holds(c),
            "miss_streaks": miss,
            "drop_watch": drop,
            "grouped": autoreg_grouped(c, flagged),
            "program_volume": programmed_rotation_volume(c)}


def apply_autoreg(day, slot, to_movements, to_sets, evidence, from_movements=None):
    """Single entry point for every autonomous program edit.

    Refuses, in order: no permission rule, missing slot, from-guard mismatch,
    unmapped movements, held slot, below-MEV result.
    """
    from datetime import timedelta
    c = conn()
    today = date.today().isoformat()
    if not autoreg_permitted(c):
        raise RepsError("autoreg has no standing permission (program_rule_add with subject autoreg)")
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        raise RepsError(f"no active split slot '{slot}' on '{day}'")
    match = next((d for d in split_day_order("active", c=c) if d.lower() == (day or "").strip().lower()), None)
    if match is None:
        raise RepsError(f"no active split slot '{slot}' on '{day}'")
    day = match
    cur = next((r for r in read_split("active", day, c=c) if r["slot"] == slot), None)
    if cur is None:
        raise RepsError(f"no active split slot '{slot}' on '{day}'")
    if from_movements is not None and parse_movements(from_movements) != parse_movements(cur["movements"]):
        raise RepsError(f"from-guard mismatch: slot {slot} on '{day}' holds '{cur['movements']}', "
                 f"not '{from_movements.strip().lower()}' (refusing to clobber a concurrent edit)")
    to_movements = (to_movements or "").strip().lower()
    if not to_movements:
        raise RepsError("movements cannot be empty")
    try:
        to_sets = int(to_sets)
    except (TypeError, ValueError):
        raise RepsError("sets must be an integer")
    if to_sets <= 0:
        raise RepsError("sets must be positive")
    if not (evidence or "").strip():
        raise RepsError("evidence is required")
    for move in parse_movements(to_movements):
        if lift_muscles(c, move) is None:
            raise RepsError(f"'{move}' is not a known lift, split unchanged")
    held = c.execute("SELECT * FROM autoreg_holds WHERE day = ? AND movements = ? AND hold_until >= ?",
                     (day, cur["movements"], today)).fetchone()
    if held:
        raise RepsError(f"slot {slot} on '{day}' is held until {held['hold_until']}, revert first")
    simulated = [dict(r) for r in read_split("active", c=c)]
    for r in simulated:
        if r["day"] == day and r["slot"] == slot:
            r["movements"], r["sets"] = to_movements, to_sets
            break
    affected = muscles_for_movements(c, cur["movements"]) | muscles_for_movements(c, to_movements)
    rotation = get_rotation(c)
    days = rotation_length_days(rotation)
    after = programmed_rotation_volume(c, simulated, rotation=rotation)
    below = mev_floor_warnings(after, affected, days)
    if below:
        raise RepsError("below MEV, refusing: " + "; ".join(below))
    # MRV ceiling: the add path must not push a muscle past its recoverable max.
    from .constants import load_constants as _lc
    _constants = _lc()
    over = []
    for muscle in sorted(affected & _constants.muscles.keys()):
        mrv = rotation_bands(_constants.muscles[muscle], days)["mrv"]
        if mrv is not None and after[muscle] > mrv:
            over.append(f"{muscle}: programmed {after[muscle]} sets per {days} days over MRV {mrv:.2f}")
    if over:
        raise RepsError("above MRV, refusing: " + "; ".join(over))
    if parse_movements(to_movements) != parse_movements(cur["movements"]):
        action = "swap"
    elif to_sets < cur["sets"]:
        action = "trim"
    else:
        action = "add"
    from .program import _write_slot
    import sqlite3 as _sqlite3
    try:
        _write_slot(c, "active", day, slot, parse_movements(to_movements), to_sets)
    except (_sqlite3.IntegrityError, RepsError) as e:
        c.rollback()
        raise RepsError(f"split write refused: {e}")
    hold_until = None
    if action in ("trim", "swap"):
        hold_until = (date.today() + timedelta(days=days)).isoformat()
        c.execute("INSERT INTO autoreg_holds (day, movements, action, set_on, hold_until, reason) "
                  "VALUES (?, ?, ?, ?, ?, ?)",
                  (day, to_movements, action, today, hold_until, evidence.strip()))
    cur_change = c.execute(
        "INSERT INTO autoreg_changes (date, action, day, slot, before_movements, before_sets, "
        "after_movements, after_sets, evidence, reverted_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (today, action, day, slot, cur["movements"], cur["sets"], to_movements, to_sets, evidence.strip()))
    c.commit()
    return {"autoreg": action, "day": day, "slot": slot,
            "before": {"movements": cur["movements"], "sets": cur["sets"]},
            "after": {"movements": to_movements, "sets": to_sets},
            "hold_until": hold_until, "change_id": cur_change.lastrowid,
            "evidence": evidence.strip()}


def list_autoreg_changes():
    c = conn()
    rows = c.execute("SELECT * FROM autoreg_changes ORDER BY id").fetchall()
    return [{**dict(r), "reverted": r["reverted_on"] is not None} for r in rows]


def revert_autoreg_change(change_id):
    """Restore before state exactly; clears matching unexpired holds."""
    c = conn()
    today = date.today().isoformat()
    try:
        change_id = int(change_id)
    except (TypeError, ValueError):
        raise RepsError("no such autoreg change")
    row = c.execute("SELECT * FROM autoreg_changes WHERE id = ?", (change_id,)).fetchone()
    if not row:
        raise RepsError("no such autoreg change")
    if row["reverted_on"] is not None:
        raise RepsError(f"change {change_id} already reverted on {row['reverted_on']}")
    cur = next((r for r in read_split("active", row["day"], c=c) if r["slot"] == row["slot"]), None)
    if (cur is None or parse_movements(cur["movements"]) != parse_movements(row["after_movements"])
            or cur["sets"] != row["after_sets"]):
        raise RepsError(f"slot {row['slot']} on '{row['day']}' no longer matches the recorded after-state, reconcile manually")
    from .program import _write_slot as _restore_slot
    _restore_slot(c, "active", row["day"], row["slot"],
                  parse_movements(row["before_movements"]), row["before_sets"])
    c.execute("UPDATE autoreg_changes SET reverted_on = ? WHERE id = ?", (today, change_id))
    cleared = c.execute("DELETE FROM autoreg_holds WHERE day = ? AND movements = ? AND hold_until >= ?",
                        (row["day"], row["after_movements"], today)).rowcount
    c.commit()
    return {"reverted": change_id, "day": row["day"], "slot": row["slot"],
            "restored": {"movements": row["before_movements"], "sets": row["before_sets"]},
            "holds_cleared": cleared}
