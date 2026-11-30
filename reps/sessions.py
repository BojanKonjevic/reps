from datetime import date, datetime, timedelta

from .blocks import block_on, require_block
from .constants import clean_muscles, load_constants
from .db import conn, open_workout
from .e1rm import e1rm as e1rm_of
from .errors import Fix, GateItem, RepsError
from .vocab import WorkoutStatus, values
from .muscles import _levenshtein, attach_muscles, best_e1rm
from .program import (active_deloads, best_split_day, consume_session_flags,
                      day_movements, deload_covers, ensure_lift,
                      lift_is_bodyweight_only, lift_muscles,
                      parse_active_split_days, set_lift_muscles,
                      split_all_movements, split_day_order)
from .records import personal_records


def staleness(workout, today=None, c=None):
    """One stale-workout computation for plan, audit, and start.

    Assembly: threshold reads live here so the three callers cannot drift.
    Returns {"is_stale", "age_days", "last_set_created"}. Pass c to reuse
    the caller's connection; otherwise a short-lived one is opened and closed.
    """
    today = today or date.today()
    own = c is None
    if own:
        from .db import conn as _conn
        c = _conn()
    try:
        try:
            age_days = (today - date.fromisoformat(workout["date"])).days
        except ValueError:
            age_days = 0
        last = c.execute("SELECT created FROM sets WHERE workout_id = ? ORDER BY id DESC LIMIT 1",
                         (workout["id"],)).fetchone()
        last_created = last["created"] if last else None
        thresholds = load_constants().thresholds
        gap_over = False
        if last_created:
            try:
                gap_over = (datetime.now() - datetime.fromisoformat(last_created)).total_seconds() > thresholds.stale_workout_hours * 3600
            except ValueError:
                gap_over = False
        return {"is_stale": workout["date"] != today.isoformat()
                or age_days >= thresholds.stale_workout_days or gap_over,
                "age_days": age_days, "last_set_created": last_created}
    finally:
        if own:
            try:
                c.close()
            except Exception:
                pass


def last_done(c):
    """Most recent done session carrying sets (replaces every inline copy)."""
    return c.execute(
        "SELECT w.date, w.id, w.split_day FROM workouts w WHERE w.status = 'done' "
        "AND EXISTS (SELECT 1 FROM sets s WHERE s.workout_id = w.id) "
        "ORDER BY w.date DESC, w.id DESC LIMIT 1").fetchone()


def set_workout_duration(workout_id: int, duration_min: int | None) -> dict:
    """Record the user's elapsed time for an already completed workout."""
    if duration_min is not None and (type(duration_min) is not int or not 0 < duration_min <= 2**63 - 1):
        raise RepsError("duration must be a positive whole number of minutes")
    c = conn()
    with c:
        updated = c.execute(
            "UPDATE workouts SET reported_duration_min = ? WHERE id = ? AND status = 'done'",
            (duration_min, workout_id),
        )
        if not updated.rowcount:
            raise RepsError("duration can only be set for a completed workout")
    return {"workout_id": workout_id, "reported_duration_min": duration_min}


def session_duration_min(created, reported_duration_min: int | None = None):
    """Reported minutes if provided, otherwise the first-to-last-set span.

    Prompt chatter and the closing note don't count, only set timestamps.
    A lone set spans 0.0, no sets is None. Unparseable stamps are ignored,
    never invented.
    """
    if reported_duration_min is not None:
        return reported_duration_min
    stamps = []
    for raw in created:
        try:
            stamps.append(datetime.fromisoformat(raw))
        except (ValueError, TypeError):
            continue
    if not stamps:
        return None
    return round((max(stamps) - min(stamps)).total_seconds() / 60, 1)


def break_threshold() -> int:
    """Days since the last done session that counts as a break (V11 owner).

    Plan, signals, and the snapshot status all compare against this;
    the dashboard reads the emitted break facts, never the threshold.
    """
    return load_constants().thresholds.break_days + 1


def session_prs(workout_id):
    """Computed PR flags per set in a workout (replaces hand-reasoned reports)."""
    c = conn()
    try:
        workout_id = int(workout_id)
    except (TypeError, ValueError):
        raise RepsError("no such workout")
    w = c.execute("SELECT * FROM workouts WHERE id = ?", (workout_id,)).fetchone()
    if not w:
        raise RepsError("no such workout")
    block = block_on(c, w["date"])
    block_bests = []
    from .e1rm import is_e1rm_counting_set

    out = []
    for ex in c.execute("SELECT DISTINCT exercise FROM sets WHERE workout_id = ?",
                        (workout_id,)).fetchall():
        exercise = ex["exercise"]
        hist = c.execute(
            "SELECT s.id, s.weight, s.reps, s.created, w.date FROM sets s "
            "JOIN workouts w ON w.id = s.workout_id "
            "WHERE s.exercise = ? AND (w.status = 'done' OR w.id = ?) "
            "ORDER BY s.created, s.id", (exercise, workout_id)).fetchall()
        flags = personal_records([dict(r) for r in hist])
        current = [dict(r) for r in c.execute(
            "SELECT id, weight, reps FROM sets WHERE workout_id = ? AND exercise = ?",
            (workout_id, exercise))]
        out.extend({"set_id": r["id"], "exercise": exercise, "is_pr": flags.get(r["id"], False)}
                   for r in current)
        if block and not any(flags.get(r["id"], False) for r in current):
            previous = [e1rm_of(r["weight"], r["reps"]) for r in hist
                        if block["start_date"] <= r["date"] < w["date"]
                        and is_e1rm_counting_set(r["reps"])]
            best = max((e1rm_of(r["weight"], r["reps"]) for r in current
                        if is_e1rm_counting_set(r["reps"])), default=None)
            if previous and best is not None and best > max(previous):
                block_bests.append({"exercise": exercise, "e1rm": round(best, 1)})
    return {"workout_id": workout_id, "prs": sorted(out, key=lambda e: e["set_id"]),
            "block_bests": sorted(block_bests, key=lambda item: item["exercise"])}


def _check_split_day(c, split_day):
    if not isinstance(split_day, str) or not c.execute(
        "SELECT 1 FROM split_day WHERE name = ?", (split_day,)
    ).fetchone():
        raise RepsError("split day must be a known training day")


def start_workout(note, day=None, split_day=None):
    if note is None:
        note = ""
    if not isinstance(note, str):
        raise RepsError("note must be a string")
    requested = _workout_date(day) if day is not None else None
    c = conn()
    with c:
        c.execute("BEGIN IMMEDIATE")
        if split_day is not None:
            _check_split_day(c, split_day)
        existing = open_workout(c)
        if existing:
            if requested is not None and requested != existing["date"]:
                raise RepsError("close the open workout before starting a different date")
            require_block(c, existing["date"])
            if split_day is not None:
                if existing["split_day"] not in (None, split_day):
                    raise RepsError("use workout correction to change the recorded split day")
                c.execute("UPDATE workouts SET split_day = ? WHERE id = ?", (split_day, existing["id"]))
            sets_n = c.execute("SELECT COUNT(*) n FROM sets WHERE workout_id = ?", (existing["id"],)).fetchone()["n"]
            last = c.execute("SELECT created FROM sets WHERE workout_id = ? ORDER BY id DESC LIMIT 1", (existing["id"],)).fetchone()
            age_days = (date.today() - date.fromisoformat(existing["date"])).days
            return {"workout_id": existing["id"], "reused": True, "date": existing["date"],
                    "age_days": age_days, "sets": sets_n,
                    "last_set_created": last["created"] if last else None}
        workout_day = requested or date.today().isoformat()
        block = require_block(c, workout_day)
        if workout_day == date.today().isoformat() and block["end_date"] is not None:
            raise RepsError("this block is closed. Start a new block before logging training")
        cur = c.execute("INSERT INTO workouts (date, status, notes, split_day) VALUES (?, 'open', ?, ?)",
                        (workout_day, note, split_day))
        return {"workout_id": cur.lastrowid, "reused": False, "date": workout_day}


def _workout_date(value):
    try:
        day = date.fromisoformat(value)
    except (ValueError, TypeError):
        raise RepsError("date must be YYYY-MM-DD") from None
    if day.isoformat() != value:
        raise RepsError("date must be YYYY-MM-DD")
    if day > date.today():
        raise RepsError("workout date cannot be in the future")
    return day.isoformat()


def _check_note(note, field="note", max_len=2000):
    if note is None:
        return ""
    if not isinstance(note, str):
        raise RepsError(f"{field} must be a string")
    if len(note) > max_len:
        raise RepsError(f"{field} is too long ({len(note)} > {max_len} chars)")
    return note


def log_set(exercise, weight, reps, note, muscles, bodyweight=False):
    from .e1rm import check_reps_entry, check_weight_entry
    c = conn()
    w = open_workout(c)
    if not w:
        raise RepsError("no open workout, run start first (workouts are only created explicitly)")
    if not isinstance(exercise, str):
        raise RepsError("exercise must be a string")
    exercise = exercise.strip().lower()
    if not exercise:
        raise RepsError("exercise is required")
    weight = check_weight_entry(weight)
    reps = check_reps_entry(reps)
    note = _check_note(note, "note")
    if not isinstance(muscles, str):
        raise RepsError("muscles must be a comma-separated string")
    muscles = clean_muscles(muscles)
    # Fail closed on unknown muscles: strays never reach lift_muscle.
    if muscles:
        from .constants import load_constants as _lc
        try:
            known = set(_lc().muscles) | set(_lc().untracked)
        except RepsError:
            known = set()
        strays = [m for m in muscles.split(",") if m and m not in known]  # sanctioned: input-boundary parse of a validated arg
        if strays:
            raise RepsError(f"unknown muscle(s) {strays}; use a tracked/untracked name from constants.json")

    mapping = lift_muscles(c, exercise)
    if weight == 0:
        if bodyweight:
            pass
        elif not mapping or not lift_is_bodyweight_only(c, exercise):
            raise RepsError(f"zero weight not allowed for '{exercise}' (not a bodyweight-only exercise, add bw flag for bodyweight moves)")

    if mapping is None:
        if not muscles:
            raise RepsError(f"muscles required for new exercise '{exercise}' (no mapping in lift_muscle_map)")
        ensure_lift(c, exercise)
        set_lift_muscles(c, exercise, muscles, 1 if bodyweight else 0)
    elif not muscles:
        muscles = ",".join(mapping)

    constants = load_constants()
    warn_ratio = constants.thresholds.e1rm_warn_ratio
    dup_dist = constants.thresholds.duplicate_name_distance
    warnings = []
    if w["date"] != date.today().isoformat():
        warnings.append(f"open workout is from {w['date']}, not today; confirm this set belongs there")
    for other in c.execute("SELECT DISTINCT exercise FROM sets").fetchall():
        if other["exercise"] != exercise and _levenshtein(exercise, other["exercise"]) <= dup_dist:
            warnings.append(f"'{exercise}' is close to existing exercise '{other['exercise']}'; confirm spelling")
            break
    new_e1rm = e1rm_of(weight, reps)
    if weight > 0:
        best = best_e1rm(c, exercise)
        if best > 0 and new_e1rm > best * warn_ratio:
            warnings.append(f"e1RM {new_e1rm:.1f} is over {round((warn_ratio - 1) * 100)}% above best {best:.1f} for '{exercise}'; confirm weight and reps")
        prev = c.execute("SELECT weight, reps FROM sets WHERE workout_id = ? AND exercise = ? ORDER BY id DESC LIMIT 1", (w["id"], exercise)).fetchone()
        if prev:
            prev_e1rm = e1rm_of(prev["weight"], prev["reps"])
            if prev_e1rm > 0 and new_e1rm < prev_e1rm / 3:
                warnings.append(f"e1RM {new_e1rm:.1f} is under a third of this workout's earlier {prev_e1rm:.1f} for '{exercise}'; confirm weight and reps")
    # muscles arrives as an MCP comma string (split once, at the input boundary);
    # mapping is already a list from lift_muscles().
    if mapping and muscles and set(muscles.split(",")) != set(mapping):  # sanctioned: input-boundary parse
        raise RepsError(f"logged muscles {muscles} differ from the mapping for '{exercise}' ({','.join(mapping)}); "
                        f"the mapping is authoritative, log a genuine variation under its own exercise name "
                        f"or change it everywhere with muscle_map_set")

    # Refusals above leave the lift untouched: the bodyweight flag flips only
    # on the validated write path below.
    if mapping is not None and bodyweight and not lift_is_bodyweight_only(c, exercise):
        c.execute("UPDATE lift SET is_bodyweight_only = 1 WHERE exercise = ?", (exercise,))

    wid = w["id"]
    created = datetime.now().isoformat(timespec="seconds")
    cur = c.execute(
        "INSERT INTO sets (workout_id, exercise, weight, reps, note, created) VALUES (?, ?, ?, ?, ?, ?)",
        (wid, exercise, weight, reps, note, created),
    )
    set_id = cur.lastrowid
    c.commit()
    out = {"set_id": set_id, "workout_id": wid}
    if warnings:
        out["warnings"] = warnings
    return out


def update_set(set_id, field, value):
    from .e1rm import check_reps_entry, check_weight_entry
    allowed = {"weight", "reps", "exercise", "note"}
    if field == "muscles":
        raise RepsError("per-set muscles are gone, the mapping is authoritative; run muscle_map_set for the exercise")
    if field not in allowed:
        raise RepsError("field must be one of weight reps exercise note")
    c = conn()
    try:
        set_id = int(set_id)
    except (TypeError, ValueError):
        raise RepsError("no such set")
    existing = c.execute("SELECT * FROM sets WHERE id = ?", (set_id,)).fetchone()
    if not existing:
        raise RepsError("no such set")
    if field == "exercise":
        if not isinstance(value, str):
            raise RepsError("exercise must be a string")
        value = value.strip().lower()
        if not value:
            raise RepsError("exercise is required")
        if lift_muscles(c, value) is None:
            raise RepsError(f"exercise '{value}' is not a known lift")
    if field == "weight":
        if value == "":
            raise RepsError("weight cannot be empty, pass a number or delete the set")
        value = check_weight_entry(value)
        # Validate zero-weight against exercise type
        if value == 0:
            if not lift_is_bodyweight_only(c, existing["exercise"]):
                raise RepsError(f"zero weight not allowed for '{existing['exercise']}' (not a bodyweight-only exercise)")
    if field == "reps":
        value = check_reps_entry(value)
    if field == "note":
        value = _check_note(value, "note")
    warnings = []
    if field in ("weight", "reps"):
        new_weight = value if field == "weight" else existing["weight"]
        new_reps = value if field == "reps" else existing["reps"]
        if new_weight > 0:
            new_e1rm = e1rm_of(new_weight, new_reps)
            best = best_e1rm(c, existing["exercise"], exclude_set=int(set_id))
            warn_ratio = load_constants().thresholds.e1rm_warn_ratio
            if best > 0 and new_e1rm > best * warn_ratio:
                warnings.append(f"e1RM {new_e1rm:.1f} is over {round((warn_ratio - 1) * 100)}% above best {best:.1f} for '{existing['exercise']}'; confirm weight and reps")
    _SET_FIELD_SQL = {"weight": "UPDATE sets SET weight = ? WHERE id = ?",
                        "reps": "UPDATE sets SET reps = ? WHERE id = ?",
                        "exercise": "UPDATE sets SET exercise = ? WHERE id = ?",
                        "note": "UPDATE sets SET note = ? WHERE id = ?"}
    c.execute(_SET_FIELD_SQL[field], (value, int(set_id)))
    c.commit()
    out = {"updated": int(set_id)}
    if warnings:
        out["warnings"] = warnings
    return out


def end_workout(note, force=None):
    c = conn()
    w = open_workout(c)
    if not w:
        raise RepsError("no open workout")
    outstanding = end_gate_items(c, w, note if not force else (note + f" {force}" if note else force))
    hard = [o for o in outstanding if o.get("hard")]
    if hard:
        lines = [f"cannot close workout {w['id']}, {len(hard)} hard items outstanding (force cannot skip these):", ""]
        for o in hard:
            lines.append(f"  {o['item']}\n    {o['fix']}")
        raise RepsError("\n".join(lines))
    if outstanding and not force:
        lines = [f"cannot close workout {w['id']}, {len(outstanding)} items outstanding:", ""]
        for o in outstanding:
            lines.append(f"  {o['item']}\n    {o['fix']}")
        lines.append("or: session_end with a force reason (the reason is written into the workout note; "
                     "writeback items only, missing muscles always block)")
        raise RepsError("\n".join(lines))
    if force:
        note = (note + f" (forced: {force})").strip() if note else f"(forced: {force})"
    if note:
        old = w["notes"]
        combined = (old + " " + note).strip() if old else note
        c.execute("UPDATE workouts SET notes = ? WHERE id = ?", (combined, w["id"]))
    c.execute("UPDATE workouts SET status = 'done' WHERE id = ?", (w["id"],))
    consumed = consume_session_flags(c, w["id"])
    c.commit()
    n = c.execute("SELECT COUNT(*) n FROM sets WHERE workout_id = ?", (w["id"],)).fetchone()["n"]
    out = {"closed": w["id"], "sets": n, "flags_consumed": consumed,
           "next": "audit this session, then sync, then commit workouts.sql"}
    if force:
        out["forced"] = force
    return out


def mark_rest(day, note):
    try:
        day = date.fromisoformat(day).isoformat() if isinstance(day, str) else (_ for _ in ()).throw(ValueError())
    except (ValueError, TypeError, AttributeError):
        raise RepsError("date must be YYYY-MM-DD")
    note = _check_note(note, "note")
    c = conn()
    if date.fromisoformat(day) > date.today():
        raise RepsError("rest date cannot be in the future")
    if open_workout(c):
        raise RepsError("open workout exists, end or delete it before marking a rest day")
    rows = c.execute("SELECT * FROM workouts WHERE date = ?", (day,)).fetchall()
    if any(r["status"] != "rest" for r in rows):
        raise RepsError(f"already trained on {day}, cannot mark it rest")
    rest_rows = [r for r in rows if r["status"] == "rest"]
    if rest_rows:
        rid = rest_rows[0]["id"]
        appended = False
        if note:
            old = rest_rows[0]["notes"]
            combined = (old + " " + note).strip() if old else note
            c.execute("UPDATE workouts SET notes = ? WHERE id = ?", (combined, rid))
            c.commit()
            appended = True
        return {"rest_id": rid, "date": day, "appended": appended}
    if not note:
        return {"rest_id": None, "date": day, "appended": False}
    cur = c.execute("INSERT INTO workouts (date, status, notes) VALUES (?, 'rest', ?)", (day, note))
    c.commit()
    return {"rest_id": cur.lastrowid, "date": day, "appended": False}


def get_today():
    c = conn()
    w = open_workout(c)
    today = date.today().isoformat()
    rest = c.execute("SELECT * FROM workouts WHERE date = ? AND status = 'rest' ORDER BY id", (today,)).fetchone()
    rest_json = dict(rest) if rest else None
    if not w:
        return {"open": False, "rest": rest_json}
    sets = c.execute("SELECT * FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)).fetchall()
    return {"open": True, "workout": dict(w), "sets": attach_muscles(c, sets), "rest": rest_json}


def list_exercises():
    c = conn()
    rows = c.execute("SELECT DISTINCT exercise FROM sets ORDER BY exercise").fetchall()
    return [r["exercise"] for r in rows]


def get_history(exercise, limit):
    try:
        limit = max(1, min(2000, int(limit)))
    except (TypeError, ValueError):
        raise RepsError("limit must be an integer")
    if not isinstance(exercise, str):
        raise RepsError("exercise must be a string")
    c = conn()
    rows = c.execute(
        "SELECT s.*, w.date FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE s.exercise = ? ORDER BY s.id DESC LIMIT ?",
        (exercise.strip().lower(), limit),
    ).fetchall()
    return attach_muscles(c, rows)


def get_stats():
    c = conn()
    workouts = c.execute("SELECT id, date, status FROM workouts ORDER BY date").fetchall()
    out = {"workouts": len([w for w in workouts if w["status"] != "rest"]), "by_exercise": {}}
    rows = c.execute("SELECT exercise, COUNT(*) n, MAX(e1rm(weight, reps)) max_e1rm, MAX(weight) max_w FROM sets GROUP BY exercise").fetchall()

    for r in rows:
        max_e1rm = r["max_e1rm"]
        # Corrupt rows yield NULL e1RM via the UDF; surface honestly, never traceback.
        out["by_exercise"][r["exercise"]] = {"sets": r["n"], "max_weight": r["max_w"], "max_e1rm": round(max_e1rm, 1) if max_e1rm is not None else None}
    return out


def record_bodyweight(kg, note, day=None):
    import math
    c = conn()
    if day is None or day == "":
        day = date.today().isoformat()
    else:
        try:
            day = date.fromisoformat(day).isoformat() if isinstance(day, str) else (_ for _ in ()).throw(ValueError())
        except (ValueError, TypeError, AttributeError):
            raise RepsError("date must be YYYY-MM-DD")
        if date.fromisoformat(day) > date.today():
            raise RepsError("bodyweight date cannot be in the future")
    try:
        kg = float(kg)
    except (TypeError, ValueError):
        raise RepsError("bodyweight must be a number")
    if not math.isfinite(kg):
        raise RepsError("bodyweight must be finite (nan/inf rejected)")
    if kg <= 0:
        raise RepsError("bodyweight must be positive")
    if kg < 20 or kg > 300:
        raise RepsError(f"bodyweight {kg}kg is implausible, confirm the value")
    note = _check_note(note, "note")
    cur = c.execute("INSERT INTO bodyweight (date, kg, note) VALUES (?, ?, ?)", (day, kg, note))
    c.commit()
    return {"weigh_id": cur.lastrowid, "date": day, "kg": kg}


def delete_bodyweight(day):
    try:
        day = date.fromisoformat(day).isoformat() if isinstance(day, str) else (_ for _ in ()).throw(ValueError())
    except (ValueError, TypeError, AttributeError):
        raise RepsError("date must be YYYY-MM-DD")
    c = conn()
    rows = c.execute("SELECT id FROM bodyweight WHERE date = ?", (day,)).fetchall()
    if not rows:
        raise RepsError(f"no bodyweight entry on {day}")
    c.execute("DELETE FROM bodyweight WHERE date = ?", (day,))
    c.commit()
    return {"date": day, "deleted": len(rows)}


def end_gate_items(c, w, note):
    """Preconditions for closing a workout. Returns list of {item, fix, ...}.

    Fixes travel as typed Fix(tool, args) verified against the MCP registry
    (tests/test_docs.py); the human "fix" string is rendered from the real
    tool name, never invented prose.
    """
    outstanding = []
    missing = c.execute("""
        SELECT s.id, s.exercise FROM sets s
        LEFT JOIN set_muscle sm ON sm.set_id = s.id
        WHERE s.workout_id = ? AND sm.muscle IS NULL
    """, (w["id"],)).fetchall()
    for m in missing:
        outstanding.append(GateItem(
            f"set {m['id']} ({m['exercise']}) has no muscles",
            Fix("muscle_map_set", {"exercise": m["exercise"]}), hard=True).as_dict())
    trained = [r["exercise"] for r in c.execute(
        "SELECT DISTINCT exercise FROM sets WHERE workout_id = ?", (w["id"],)).fetchall()]
    judged = {r["exercise"] for r in c.execute(
        "SELECT DISTINCT exercise FROM progression WHERE workout_id = ?", (w["id"],)).fetchall()}
    for ex in sorted(set(trained) - judged):
        outstanding.append(GateItem(
            f"missing progression: {ex}",
            Fix("progression_set", {"exercise": ex},
                detail="with verdict and next target")).as_dict())
    known = split_all_movements("active", c=c)
    unreconciled = sorted(set(trained) - known)
    if unreconciled:
        day = w["split_day"] or best_split_day(trained, c=c) or (split_day_order("active", c=c)[:1] or ["Upper A"])[0]
        performed = [r["exercise"] for r in c.execute(
            "SELECT exercise, MIN(id) m FROM sets WHERE workout_id = ? GROUP BY exercise ORDER BY m",
            (w["id"],)).fetchall()]
        anchor = next((ex for ex in reversed(performed) if ex in day_movements(day, c=c)), None)
        after = f" after \"{anchor}\"" if anchor else ""
        for ex in unreconciled:
            outstanding.append(GateItem(
                f"unreconciled slot: {ex} (not in any active split day)",
                Fix("program_split_reconcile", {"day": day},
                    detail=f"on {day!r}{after}")).as_dict())
    deloads = active_deloads(c)
    if deloads:
        day_moves = parse_active_split_days(c)
        covered = [ex for ex in trained if deload_covers(deloads, ex, day_moves)]
        if covered:
            combined = ((w["notes"] + " " + note) if w["notes"] else note).lower()
            if "deload" not in combined:
                outstanding.append({"item": f"deload session covers {', '.join(sorted(set(covered)))} but the note has no 'deload'",
                                    "fix": "session_end with deload in the note"})
    return outstanding


def check_end_gate(note=""):
    c = conn()
    w = open_workout(c)
    if not w:
        raise RepsError("no open workout")
    outstanding = end_gate_items(c, w, note)
    if outstanding:
        lines = [f"workout {w['id']} not ready to close, {len(outstanding)} items outstanding:"]
        for o in outstanding:
            lines.append(f"  {o['item']}\n    {o['fix']}")
        raise RepsError("\n".join(lines))
    return {"ready": w["id"]}


def delete_set(set_id):
    try:
        set_id = int(set_id)
    except (TypeError, ValueError):
        raise RepsError("no such set")
    c = conn()
    row = c.execute("SELECT s.*, w.date FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE s.id = ?", (set_id,)).fetchone()
    if not row:
        raise RepsError("no such set")
    c.execute("DELETE FROM sets WHERE id = ?", (set_id,))
    c.commit()
    return {"deleted": set_id, "workout_id": row["workout_id"], "date": row["date"],
            "was": {"exercise": row["exercise"], "weight": row["weight"], "reps": row["reps"]}}


def delete_workout(workout_id):
    try:
        workout_id = int(workout_id)
    except (TypeError, ValueError):
        raise RepsError("no such workout")
    c = conn()
    row = c.execute("SELECT * FROM workouts WHERE id = ?", (workout_id,)).fetchone()
    if not row:
        raise RepsError("no such workout")
    n = c.execute("SELECT COUNT(*) n FROM sets WHERE workout_id = ?", (workout_id,)).fetchone()["n"]
    c.execute("DELETE FROM sets WHERE workout_id = ?", (workout_id,))
    c.execute("DELETE FROM workouts WHERE id = ?", (workout_id,))
    c.commit()
    return {"deleted_workout": workout_id, "date": row["date"], "deleted_sets": n}


def update_workout(workout_id, field, value):
    allowed = {"notes", "date", "status", "split_day"}
    if field not in allowed:
        raise RepsError("field must be one of notes date status split_day")
    try:
        workout_id = int(workout_id)
    except (TypeError, ValueError):
        raise RepsError("no such workout")
    if field == "date":
        value = _workout_date(value)
    if field == "status" and value not in values(WorkoutStatus):
        raise RepsError(f"status must be one of {', '.join(values(WorkoutStatus))}")
    if field == "notes":
        value = _check_note(value, "notes")
    c = conn()
    with c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT date, status FROM workouts WHERE id = ?", (workout_id,)).fetchone()
        if not row:
            raise RepsError("no such workout")
        new_status = value if field == "status" else row["status"]
        new_date = value if field == "date" else row["date"]
        if field in ("date", "status") and new_status != "rest":
            require_block(c, new_date)
        if field == "split_day":
            if new_status == "rest":
                raise RepsError("a rest day cannot have a workout split day")
            _check_split_day(c, value)
        if field == "status" and value == "open":
            other = c.execute("SELECT id FROM workouts WHERE status = 'open' AND id != ?", (int(workout_id),)).fetchone()
            if other:
                raise RepsError(f"workout {other['id']} is already open; end or delete it first")
        if field == "status" and value == "rest":
            n = c.execute("SELECT COUNT(*) n FROM sets WHERE workout_id = ?", (int(workout_id),)).fetchone()["n"]
            if n > 0:
                raise RepsError("workout has sets, cannot mark it rest (move or delete them first)")
            dup = c.execute("SELECT id FROM workouts WHERE date = ? AND status = 'rest' AND id != ?",
                            (row["date"], int(workout_id))).fetchone()
            if dup:
                raise RepsError(f"{row['date']} already has a rest row (id {dup['id']}), add a note there instead of doubling up")
        _WORKOUT_FIELD_SQL = {"notes": "UPDATE workouts SET notes = ? WHERE id = ?",
                                "date": "UPDATE workouts SET date = ? WHERE id = ?",
                                "status": "UPDATE workouts SET status = ?, split_day = CASE WHEN ? = 'rest' THEN NULL ELSE split_day END WHERE id = ?",
                                "split_day": "UPDATE workouts SET split_day = ? WHERE id = ?"}
        params = (value, value, workout_id) if field == "status" else (value, workout_id)
        c.execute(_WORKOUT_FIELD_SQL[field], params)
        return {"updated_workout": int(workout_id), "field": field}


def get_session(datestr):
    try:
        day = date.fromisoformat(datestr).isoformat() if isinstance(datestr, str) else (_ for _ in ()).throw(ValueError())
    except (ValueError, TypeError, AttributeError):
        raise RepsError("date must be YYYY-MM-DD")
    c = conn()
    wrows = c.execute("SELECT * FROM workouts WHERE date = ? ORDER BY id", (day,)).fetchall()
    out = []
    for w in wrows:
        sets = c.execute("SELECT * FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)).fetchall()
        out.append({"workout": dict(w), "sets": attach_muscles(c, sets)})
    return {"date": day, "workouts": out,
            "rest": day <= date.today().isoformat() and not any(w["sets"] for w in out)}


def get_session_range(fromstr, tostr):
    try:
        d0 = date.fromisoformat(fromstr).isoformat() if isinstance(fromstr, str) else (_ for _ in ()).throw(ValueError())
        d1 = date.fromisoformat(tostr).isoformat() if isinstance(tostr, str) else (_ for _ in ()).throw(ValueError())
    except (ValueError, TypeError, AttributeError):
        raise RepsError("dates must be YYYY-MM-DD")
    c = conn()
    wrows = c.execute("SELECT * FROM workouts WHERE date >= ? AND date <= ? ORDER BY date, id", (d0, d1)).fetchall()
    out = []
    for w in wrows:
        sets = c.execute("SELECT * FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)).fetchall()
        out.append({"workout": dict(w), "sets": attach_muscles(c, sets)})
    return {"from": d0, "to": d1, "workouts": out}


def get_notes(limit):
    try:
        lim = max(1, min(2000, int(limit)))
    except (TypeError, ValueError):
        lim = 200
    c = conn()
    wrows = c.execute("SELECT id, date, notes FROM workouts WHERE notes != '' ORDER BY date DESC, id DESC LIMIT ?", (lim,)).fetchall()
    srows = c.execute(
        "SELECT s.id, s.exercise, s.weight, s.reps, s.note, w.date FROM sets s "
        "JOIN workouts w ON w.id = s.workout_id WHERE s.note != '' ORDER BY w.date DESC, s.id DESC LIMIT ?", (lim,)).fetchall()
    return {"workout_notes": [dict(r) for r in wrows], "set_notes": [dict(r) for r in srows]}


def get_calendar():
    c = conn()
    wrows = c.execute("SELECT id, date, status FROM workouts ORDER BY date, id").fetchall()
    by_date = {}
    for w in wrows:
        d = by_date.setdefault(w["date"], {"date": w["date"], "workouts": [], "sets": 0})
        d["workouts"].append(w["id"])
    counts = {r["date"]: r["n"] for r in c.execute(
        "SELECT w.date AS date, COUNT(*) n FROM sets s "
        "JOIN workouts w ON w.id = s.workout_id GROUP BY w.date").fetchall()}
    days = []
    if by_date:
        day = date.fromisoformat(min(by_date))
        today = date.today()
        prev_trained = None
        while day <= today:
            iso = day.isoformat()
            entry = by_date.get(iso, {"date": iso, "workouts": [], "sets": 0})
            entry["sets"] = counts.get(iso, 0)
            entry["rest"] = not entry["sets"]
            entry["gap_since_prev"] = (day - prev_trained).days - 1 if prev_trained else None
            if not entry["rest"]:
                prev_trained = day
            days.append(entry)
            day += timedelta(days=1)
    return {"dates": days}


def get_context(n):
    try:
        limit = max(1, min(5, int(n)))
    except (TypeError, ValueError):
        limit = 3
    c = conn()
    wrows = c.execute("SELECT * FROM workouts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    recent = []
    for w in reversed(wrows):
        sets = c.execute("SELECT * FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)).fetchall()
        recent.append({"workout": dict(w), "sets": attach_muscles(c, sets)})
    best = []
    from .e1rm import cap_reps as _cap
    _cap_n = _cap()
    for r in c.execute("SELECT exercise, COUNT(*) n FROM sets GROUP BY exercise ORDER BY exercise").fetchall():
        top = c.execute(
            "SELECT weight, reps, e1rm(weight, reps) AS e1rm FROM sets WHERE exercise = ? AND reps <= ? ORDER BY e1rm DESC LIMIT 1", (r["exercise"], _cap_n)
        ).fetchone()
        last = c.execute(
            "SELECT s.weight, s.reps FROM sets s JOIN workouts w ON w.id = s.workout_id WHERE s.exercise = ? ORDER BY w.date DESC, s.id DESC LIMIT 1", (r["exercise"],)
        ).fetchone()
        best.append({"exercise": r["exercise"], "sets": r["n"],
                     "max_e1rm": round(top["e1rm"], 1) if top else None,
                     "max_weight": top["weight"] if top else None,
                     "last": dict(last) if last else None})
    totals = c.execute("SELECT COUNT(*) w FROM workouts WHERE status != 'rest'").fetchone()
    bw = [dict(r) for r in c.execute("SELECT date, kg, note FROM bodyweight ORDER BY date DESC, id DESC LIMIT 5").fetchall()]
    return {"recent": recent, "lifts": best, "workouts_total": totals["w"], "bodyweight_last": bw}
