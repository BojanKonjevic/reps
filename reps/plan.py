from datetime import date, datetime

from .adherence import adherence_block, expectation_context
from .autoreg import autoreg_block
from .blocks import current_block, lift_comparisons
from .constants import load_constants
from .db import conn, open_workout
from .goals import goal_progress
from .program import (active_deloads, compaction_due, get_rotation,
                    parse_active_split_days, slot_rows,
                    priority_needs_confirm, read_priorities,
                    rules_with_confirm, volume_block, lift_muscles)
from .progression import (comparable_exposures, exposure_history, mapped_muscles, minimum_target, prior_slots,
                          split_prefixes, target_summary)
from .records import best_e1rms
from .sessions import break_threshold, last_done, staleness
from .slots import next_slot, slot_of_session


def get_plan(slot=None, verbose=False):
    from datetime import timedelta
    c = conn()
    constants = load_constants()
    thresholds = constants.thresholds
    today = date.today()
    today_iso = today.isoformat()
    block = current_block(c, today_iso)
    comparisons = lift_comparisons(c, block["id"]).get(block["id"], {}) if block else {}

    w = open_workout(c)
    stale = None
    if w:
        stale = staleness(dict(w), today)
    last = last_done(c)
    last_session = last["date"] if last else None
    gap_days = (today - date.fromisoformat(last_session)).days if last_session else None
    on_break = gap_days is not None and gap_days >= break_threshold()

    days = parse_active_split_days(c)
    rotation = get_rotation(c)
    slot_guess = {"day": None, "basis": "no history", "confidence": "low"}
    if slot:
        slot_guess = {"day": slot, "basis": "explicit slot", "confidence": "high"}
    elif w and w["split_day"] and not stale["is_stale"]:
        slot_guess = {"day": w["split_day"], "basis": "recorded workout day", "confidence": "high"}
    else:
        last_with_sets = last
        if last_with_sets and days:
            trained = {r["exercise"] for r in c.execute(
                "SELECT DISTINCT exercise FROM sets WHERE workout_id = ?", (last_with_sets["id"],)).fetchall()}
            match = slot_of_session(list(trained), days, last_with_sets["split_day"])
            if match["day"] is None and match["candidates"]:
                slot_guess = {"day": None,
                              "basis": f"last session matches {', '.join(match['candidates'])} equally",
                              "confidence": "low"}
                best_day = None
            else:
                best_day = match["day"]
            if best_day and rotation:
                nxt = next_slot(best_day, rotation)
                if nxt["day"] is not None:
                    slot_guess = {"day": nxt["day"],
                                  "basis": f"last trained {best_day} ({last_with_sets['date']}), "
                                           f"rotation {best_day}->{nxt['day']}"
                                           + (" (rest day sits between)" if "rest day" in nxt["basis"] else ""),
                                  "confidence": "high" if match["score"] == len(trained) else "medium"}
            elif best_day:
                slot_guess = {"day": None, "basis": f"last trained {best_day}, rotation unparseable", "confidence": "low"}

    adherence = adherence_block(c)
    if adherence is not None:
        # Second basis: what the rotation prescribed for today, regardless of
        # what the last session implies. The agent states the assumption either
        # way; the user confirms or overrides.
        ctx = expectation_context(c, rotation, adherence["anchor"], today_iso)
        slot_guess["expected"] = ctx
        second = f"expected today: {ctx['day']}"
        detail = []
        if ctx["last_done"]:
            detail.append(f"last done: {ctx['last_done']['day']} {ctx['last_done']['date']}")
        if detail:
            second += " (" + "; ".join(detail) + ")"
        slot_guess["basis"] += "; " + second

    volume = (volume_block(c, today, since=block["start_date"], completed_only=True, include_plan=True)
              if block else volume_block(c, today))

    retention = thresholds.ledger_retention_days
    cutoff = (today - timedelta(days=retention - 1)).isoformat()
    # One GROUP BY over (muscle, day): previously one query per muscle plus
    # two per lift below. Shape is unchanged.
    ledger_rows = c.execute("""
        SELECT sm.muscle as muscle, w.date as day, COUNT(*) as sets
        FROM sets s
        JOIN workouts w ON w.id = s.workout_id
        JOIN set_muscle sm ON sm.set_id = s.id
        WHERE date(w.date) >= ?
        GROUP BY sm.muscle, day ORDER BY day
    """, (cutoff,)).fetchall()
    by_muscle: dict = {}
    for r in ledger_rows:
        by_muscle.setdefault(r["muscle"], []).append(r)
    ledger = {}
    for muscle in constants.muscles:
        rows = by_muscle.get(muscle, [])
        ledger[muscle] = {"sessions": len(rows), "sets": sum(r["sets"] for r in rows),
                          "last_hit": rows[-1]["day"] if rows else None}

    records = best_e1rms(c)
    last_rows = {r["exercise"]: r for r in c.execute(
        # Latest performed set per exercise: max workout date, tie-break max
        # set id. Matches the old per-lift ORDER BY w.date DESC, s.id DESC
        # LIMIT 1 exactly, in one round trip instead of one per lift.
        "SELECT s.exercise, s.weight, s.reps FROM sets s "
        "JOIN (SELECT s2.exercise AS ex, MAX(s2.id) AS id FROM sets s2 "
        "JOIN workouts w2 ON w2.id = s2.workout_id "
        "JOIN (SELECT s3.exercise AS ex3, MAX(w3.date) AS day FROM sets s3 "
        "JOIN workouts w3 ON w3.id = s3.workout_id GROUP BY s3.exercise) m "
        "ON m.ex3 = s2.exercise AND w2.date = m.day "
        "GROUP BY s2.exercise) l ON l.id = s.id").fetchall()}
    lifts = []
    for r in c.execute("SELECT exercise, COUNT(*) n FROM sets GROUP BY exercise ORDER BY exercise").fetchall():
        top = records.get(r["exercise"])
        last = last_rows.get(r["exercise"])
        lifts.append({"exercise": r["exercise"], "sets": r["n"],
                      "block": comparisons.get(r["exercise"]),
                      "best_e1rm": round(top, 1) if top is not None else None,
                      "last": {"weight": last["weight"], "reps": last["reps"]} if last else None})

    history = exposure_history(c, block["start_date"] if block else None)
    muscles = mapped_muscles(c)
    active_slots = slot_rows(c, "active")
    progression = {}
    priorities = read_priorities(c)
    deload = [dict(r) for r in active_deloads(c)]
    # Reading never consumes: consumption happens at `end` (flags touching the
    # closed session) or via explicit `flag consume`. Re-running plan is free.
    unconsumed = [dict(r) for r in c.execute("SELECT * FROM flags WHERE consumed_at IS NULL ORDER BY id").fetchall()]

    split_day = slot or slot_guess.get("day")
    split_section = None
    selected = [row for row in active_slots if row["day"] == split_day]
    if selected:
        work, before_move, open_targets = {}, {}, {}
        if block and w and not stale["is_stale"] and w["date"] >= block["start_date"]:
            for row in c.execute("SELECT exercise FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)):
                move = row["exercise"]
                if move not in before_move:
                    before_move[move] = prior_slots(work.items())
                work[move] = work.get(move, 0) + 1
            if slot_of_session(list(work), days, w["split_day"])["day"] == split_day:
                open_targets = {row["exercise"]: target_summary(row, w["id"]) for row in c.execute(
                    "SELECT * FROM progression WHERE workout_id = ?", (w["id"],))}
        slots = []
        for r, prefix in split_prefixes(selected):
            moves = r["moves"]
            anticipated = prior_slots(work.items()) + [p for p in prefix if not work.keys() & set(p["moves"])]
            entry = {"slot": r["slot"], "movements": moves, "sets": r["sets"],
                     "progression": {}, "context": {},
                     "flags": [f for f in unconsumed if f["subject"] in moves],
                     "goal": None, "notes": [], "muscles": []}
            for m in moves:
                performed = before_move.get(m)
                before = performed if performed is not None else anticipated
                exposures = history.get(m, [])
                comparable = comparable_exposures(exposures, m, split_day, before, muscles)
                target = open_targets.get(m) or next((e.target for e in reversed(comparable) if e.target), None)
                best = max(reversed(exposures), key=lambda e: e.top["e1rm"], default=None)
                last = comparable[-1] if comparable else None
                minimum = (minimum_target(last.top["weight"], last.top["reps"], constants.rep_scheme_default[0],
                                          thresholds.e1rm_cap_reps, best=records.get(m)) if last else None)
                entry["progression"][m] = target
                entry["context"][m] = {"planned_before": prefix, "comparison_before": before,
                                       "performed_before": performed,
                                       "last_comparable": last.evidence() if last else None,
                                       "best_recent": best.evidence() if best else None,
                                       "minimum_target": minimum}
                if target:
                    progression.setdefault(m, target)
                entry["notes"].extend(n["note"] for n in c.execute(
                    "SELECT note FROM movement_note WHERE exercise = ? ORDER BY id", (m,)).fetchall())
                for mu in lift_muscles(c, m) or []:
                    if mu not in entry["muscles"]:
                        entry["muscles"].append(mu)
            slots.append(entry)
        split_section = {"day": split_day, "slots": slots}

    goals = []
    by_exercise = {}
    for g in c.execute("SELECT * FROM goals WHERE status = 'active' ORDER BY deadline").fetchall():
        prog = goal_progress(c, dict(g))
        by_exercise[g["exercise"]] = {"id": g["id"], "next_checkpoint": prog["next_checkpoint"]}
        goals.append({"id": g["id"], "exercise": g["exercise"], "target_e1rm": g["target_e1rm"],
                      "deadline": g["deadline"], "next_checkpoint": prog["next_checkpoint"],
                      "on_track": prog["on_track"], "slippage": prog["slippage"],
                      "completed": prog["completed"]})
    if split_section:
        for slot_entry in split_section["slots"]:
            for m in slot_entry["movements"]:
                if m in by_exercise:
                    slot_entry["goal"] = by_exercise[m]
                    break

    rules = rules_with_confirm(c)
    needs_confirm = ([{"type": "rule", "id": r["id"], "subject": r["subject"], "expiry": r["expiry"]}
                      for r in rules if r["needs_confirm"]]
                     + priority_needs_confirm(c))

    autoreg = autoreg_block(c, history=history, muscles=muscles, slots=active_slots, include_day=True)

    bundle = {
        "today": {"open": w is not None,
                  "workout": {"id": w["id"], "date": w["date"], "status": w["status"]} if w else None,
                  "stale": stale,
                  "last_session": last_session, "gap_days": gap_days, "break": on_break},
        "block": block,
        "slot_guess": slot_guess,
        "split": split_section,
        "goals": goals,
        "rules": {"active": rules, "needs_confirm": needs_confirm},
        "volume": volume,
        "ledger": ledger,
        "lifts": lifts,
        "progression": progression,
        "flags": unconsumed,
        "priority": priorities,
        "deload": deload if deload else None,
        "autoreg": autoreg,
        "adherence": adherence,
        "compaction": compaction_due(),
    }
    if verbose:
        lines = []  # human-readable highlights; the bundle stays the contract
        if w:
            flag = "STALE" if stale["is_stale"] else "open"
            lines.append(f"workout {w['id']} {flag} (age {stale['age_days']}d, last set {stale['last_set_created']})")
        else:
            lines.append("no open workout")
        lines.append(f"last session {last_session} ({gap_days}d ago)" + (" BREAK, no PR attempts" if on_break else ""))
        lines.append(f"slot guess: {slot_guess['day']} ({slot_guess['basis']}, {slot_guess['confidence']})")
        below = [m for m, v in volume["muscles"].items() if v["status"] == "below_mev"]
        over = [m for m, v in volume["muscles"].items() if v["status"] == "above_mrv"]
        lines.append(f"below MEV: {', '.join(below) if below else 'none'}")
        if over:
            lines.append(f"above MRV: {', '.join(over)}")
        if autoreg["permitted"] and (autoreg["miss_streaks"] or autoreg["drop_watch"]):
            parts = ([f"{m['exercise']} {m['streak']}xmiss ({m['day']})" for m in autoreg["miss_streaks"]]
                     + [f"{d['exercise']} dropping ({d['day']})" for d in autoreg["drop_watch"]])
            lines.append(f"autoreg signals: {', '.join(parts)}")
        if adherence is not None and adherence["drift"]:
            lines.append(f"adherence drift: {adherence['drift_days']} non-done days, "
                         f"consider re-anchoring the rotation")
        if bundle["compaction"]["due"]:
            lines.append("compaction due")
        return {"bundle": bundle, "lines": lines}
    return bundle
