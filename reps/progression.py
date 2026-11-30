# SSOT owner: progression targets and comparable exposures. Consumers: plan, autoreg, sync, progression_show.

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import TypedDict

from .constants import load_constants
from .db import conn, open_workout
from .e1rm import cap_reps, check_reps_entry, check_weight_entry, e1rm
from .errors import RepsError
from .history import list_changes, split_map_at
from .records import best_e1rms
from .slots import slot_of_session
from .vocab import Direction, Verdict, values


class PriorSlot(TypedDict):
    moves: list[str]
    sets: int


class TopSet(TypedDict):
    weight: float
    reps: int
    e1rm: float
    note: str


class Target(TypedDict):
    verdict: str
    next: str
    direction: str
    workout_id: int


@dataclass
class Exposure:
    workout_id: int
    date: str
    day: str | None
    before: tuple[tuple[str, int], ...]
    top: TopSet | None
    target: Target | None
    notes: str
    deload: bool

    def evidence(self):
        return {"workout_id": self.workout_id, "date": self.date, "day": self.day,
                "position": len(self.before) + 1, "preceding_work": prior_slots(self.before),
                "top_set": self.top, "workout_note": self.notes}


def prior_slots(work) -> list[PriorSlot]:
    return [PriorSlot(moves=[move], sets=sets) for move, sets in work]


def split_prefixes(rows):
    """Yield each slot with the program slots ahead of it on its day."""
    for _, slots in groupby(rows, key=lambda row: row["day"]):
        prefix: list[PriorSlot] = []
        for slot in slots:
            yield slot, list(prefix)
            prefix.append(PriorSlot(moves=slot["moves"], sets=slot["sets"]))


def exposure_history(c, since: str | None) -> dict[str, list[Exposure]]:
    """Completed exposures in the active block, with their actual work order."""
    if since is None:
        return {}
    rows = c.execute(
        "SELECT w.id AS workout_id, w.date, w.notes, w.split_day, s.exercise, s.weight, s.reps, s.note, "
        "CASE WHEN s.reps <= ? THEN e1rm(s.weight, s.reps) END AS e1rm, "
        "p.verdict, p.next_weight, p.next_reps, p.direction "
        "FROM workouts w JOIN sets s ON s.workout_id = w.id "
        "LEFT JOIN progression p ON p.workout_id = w.id AND p.exercise = s.exercise "
        "WHERE w.status = 'done' AND w.date >= ? ORDER BY w.date, w.id, s.id", (cap_reps(), since),
    )
    result: dict[str, list[Exposure]] = defaultdict(list)
    program = list_changes("program", c=c)
    for day, daily_rows in groupby(rows, key=lambda row: row["date"]):
        day_map = split_map_at(program, day, c, known_only=True)
        for workout_id, workout_rows in groupby(daily_rows, key=lambda row: row["workout_id"]):
            sets = list(workout_rows)
            planned_day = slot_of_session(list({s["exercise"] for s in sets}), day_map, sets[0]["split_day"])["day"]
            work: dict[str, int] = {}
            by_lift: dict[str, Exposure] = {}
            for s in sets:
                move = s["exercise"]
                if move not in by_lift:
                    target = target_summary(s, workout_id) if s["verdict"] is not None else None
                    by_lift[move] = Exposure(workout_id, day, planned_day, tuple(work.items()), None,
                                             target, s["notes"], "deload" in s["notes"].lower())
                exposure = by_lift[move]
                if s["e1rm"] is not None and (exposure.top is None or s["e1rm"] > exposure.top["e1rm"]):
                    exposure.top = TopSet(weight=s["weight"], reps=s["reps"], e1rm=s["e1rm"], note=s["note"])
                exposure.deload |= "deload" in s["note"].lower()
                work[move] = work.get(move, 0) + 1
            for move, exposure in by_lift.items():
                if exposure.top is not None and not exposure.deload:
                    result[move].append(exposure)
    return result


def mapped_muscles(c) -> dict[str, set[str]]:
    muscles: dict[str, set[str]] = defaultdict(set)
    for row in c.execute("SELECT exercise, muscle FROM lift_muscle"):
        muscles[row["exercise"]].add(row["muscle"])
    return muscles


def comparable_exposures(exposures: list[Exposure], exercise: str, day: str, prefix: list[PriorSlot],
                         muscles: dict[str, set[str]]) -> list[Exposure]:
    """Same day and same earlier overlapping work. A planned alternate is one choice."""
    target_muscles = muscles.get(exercise, set())
    overlaps = {move for move, groups in muscles.items() if groups & target_muscles}
    options = [{(move, slot["sets"]) if move in overlaps else None for move in slot["moves"]} for slot in prefix]
    matches = []
    for exposure in exposures:
        if exposure.day != day or bool(exposure.before) != bool(prefix):
            continue
        before = [work for work in exposure.before if work[0] in overlaps]
        indices = {0}
        for choices in options:
            advanced = {i + 1 for i in indices if i < len(before) and before[i] in choices}
            indices = indices | advanced if None in choices else advanced
        if len(before) in indices:
            matches.append(exposure)
    return matches


def target_summary(row, workout_id: int) -> Target:
    return Target(verdict=row["verdict"], next=format_target(row["next_weight"], row["next_reps"]),
                  direction=row["direction"], workout_id=workout_id)


def top_e1rm_by_date(c, exercise):
    cap = cap_reps()
    sql = ("SELECT w.date as day, MAX(e1rm(s.weight, s.reps)) as e1rm, "
           "GROUP_CONCAT(DISTINCT w.notes) as notes, GROUP_CONCAT(DISTINCT s.note) as set_notes, "
           "MAX(s.created) as max_created FROM sets s JOIN workouts w ON w.id = s.workout_id "
           "WHERE s.exercise = ? AND s.reps <= ? AND w.status = 'done' GROUP BY day ORDER BY day")
    return [(r["day"], r["e1rm"], " ".join(n for n in (r["notes"], r["set_notes"]) if n),
             r["max_created"]) for r in c.execute(sql, (exercise, cap)).fetchall()]


def latest(c, *, since=None):
    """Latest progression verdict per exercise, optionally within this block."""
    return {r["exercise"]: dict(r) for r in c.execute(
        "WITH ranked AS (SELECT q.exercise, q.workout_id, "
        "ROW_NUMBER() OVER (PARTITION BY q.exercise ORDER BY w.date DESC, q.workout_id DESC) AS rank "
        "FROM progression q JOIN workouts w ON w.id = q.workout_id "
        "WHERE (? IS NULL OR w.date >= ?)) "
        "SELECT p.* FROM progression p JOIN ranked r "
        "ON r.exercise = p.exercise AND r.workout_id = p.workout_id WHERE r.rank = 1",
        (since, since),
    ).fetchall()}


def format_target(weight, reps):
    return f"{weight:g}x{reps}"


def minimum_target(weight: float, reps: int, min_reps: int, max_reps: int, *,
                   next_weight: float | None = None, best: float | None = None,
                   require_pr: bool = False) -> dict | None:
    """A single rep increase, or the first rep count that beats the anchor at the next load."""
    anchor = e1rm(weight, reps)
    if next_weight is None:
        candidates = (reps + 1,) if min_reps <= reps + 1 <= max_reps else ()
        next_weight = weight
    else:
        candidates = range(min_reps, max_reps + 1)
    for count in candidates:
        score = e1rm(next_weight, count)
        is_pr = best is not None and score > best
        extra_bodyweight_rep = weight == next_weight == 0
        if (score > anchor or extra_bodyweight_rep) and (is_pr or not require_pr):
            return {"weight": next_weight, "reps": count, "e1rm": round(score, 1), "is_pr": is_pr}
    return None


def suggest_minimum(exercise: str, weight: float, reps: int, next_weight: float | None = None,
                    min_reps: int | None = None, max_reps: int | None = None, require_pr: bool = False) -> dict:
    exercise = exercise.strip().lower()
    c = conn()
    if not c.execute("SELECT 1 FROM lift WHERE exercise = ?", (exercise,)).fetchone():
        raise RepsError(f"'{exercise}' is not a known lift")
    limit = cap_reps()
    weight = check_weight_entry(weight)
    reps = check_reps_entry(reps)
    lower = load_constants().rep_scheme_default[0] if min_reps is None else check_reps_entry(min_reps)
    upper = limit if max_reps is None else check_reps_entry(max_reps)
    if reps > limit or not lower <= upper <= limit:
        raise RepsError(f"anchor reps and target rep range must fit the {limit}-rep cap")
    if next_weight is not None:
        next_weight = check_weight_entry(next_weight)
        if next_weight <= weight:
            raise RepsError("next_weight must be a load increase")
    best = best_e1rms(c, exercise).get(exercise)
    target = minimum_target(weight, reps, lower, upper, next_weight=next_weight, best=best, require_pr=require_pr)
    return {"exercise": exercise, "target": target}


def set_progression(exercise, verdict, next_weight, next_reps, direction, note="", workout_id=None):
    import math
    if verdict not in values(Verdict):
        raise RepsError("verdict must be one of hit miss hold baseline")
    if direction not in values(Direction):
        raise RepsError("direction must be one of up flat down")
    try:
        next_weight = float(next_weight)
    except (TypeError, ValueError):
        raise RepsError("next weight must be a number")
    if not math.isfinite(next_weight):
        raise RepsError("next weight must be finite (nan/inf rejected)")
    try:
        next_reps = int(next_reps)
    except (TypeError, ValueError):
        raise RepsError("next reps must be an integer")
    if isinstance(next_reps, bool):
        raise RepsError("next reps must be an integer")
    if next_weight < 0 or next_weight > 1000:
        raise RepsError("next weight must be positive and plausible (under 1000kg)")
    if next_weight == 0:
        pass  # bodyweight check below needs the exercise row
    if next_reps <= 0:
        raise RepsError("next reps must be a positive integer")
    limit = cap_reps()
    if next_reps > limit:
        raise RepsError(f"next reps {next_reps} exceeds the {limit}-rep cap, bump weight instead")
    if not isinstance(note, str):
        raise RepsError("note must be a string")
    c = conn()
    exercise = exercise.strip().lower() if isinstance(exercise, str) else ""
    if not exercise:
        raise RepsError("exercise is required")
    if next_weight == 0:
        from .program import lift_is_bodyweight_only
        if not lift_is_bodyweight_only(c, exercise):
            raise RepsError(f"next weight cannot be zero for '{exercise}' (not a bodyweight-only exercise)")
    if workout_id is None:
        w = open_workout(c)
        if not w:
            raise RepsError("no open workout (pass workout_id to backfill a closed one)")
        workout_id = w["id"]
    else:
        try:
            workout_id = int(workout_id)
        except (TypeError, ValueError):
            raise RepsError("no such workout")
        if not c.execute("SELECT id FROM workouts WHERE id = ?", (workout_id,)).fetchone():
            raise RepsError("no such workout")
    trained = {r["exercise"] for r in c.execute("SELECT DISTINCT exercise FROM sets WHERE workout_id = ?", (workout_id,)).fetchall()}
    if exercise not in trained:
        raise RepsError(f"'{exercise}' has no sets in workout {workout_id}, nothing to judge")
    created = datetime.now().isoformat(timespec="seconds")
    c.execute(
        "INSERT INTO progression (workout_id, exercise, verdict, next_weight, next_reps, direction, note, created) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (workout_id, exercise) DO UPDATE SET verdict = excluded.verdict, "
        "next_weight = excluded.next_weight, next_reps = excluded.next_reps, "
        "direction = excluded.direction, note = excluded.note, created = excluded.created",
        (workout_id, exercise, verdict, next_weight, next_reps, direction, note, created))
    c.commit()
    return {"progression": exercise, "workout_id": workout_id, "verdict": verdict,
            "next": format_target(next_weight, next_reps),
            "next_weight": next_weight, "next_reps": next_reps, "direction": direction}


def get_progression(exercise=None):
    c = conn()
    if exercise:
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM progression WHERE exercise = ? ORDER BY workout_id DESC",
            (exercise.strip().lower(),)).fetchall()]
    else:
        rows = [dict(r) for r in latest(c).values()]
        rows.sort(key=lambda r: r["exercise"])
    out = []
    for d in rows:
        d["next"] = format_target(d["next_weight"], d["next_reps"])
        out.append(d)
    return out
