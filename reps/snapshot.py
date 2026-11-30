# SSOT owner: snapshot views (derived facts emitted for the dashboard).
# Consumers: sync.build_snapshot, dashboard (generated schemas only).
# Every classification here is computed in Python and tested with literal
# oracles; TS only selects, filters by UI state, formats, and lays out.

from datetime import date, datetime, timedelta

from .adherence import adherence_snapshot
from .blocks import bodyweight_summary, current_block, blocks_view, lift_comparisons, slot_diff_text
from .autoreg import autoreg_block
from .constants import load_constants
from .models import SNAPSHOT_SCHEMA_VERSION
from .e1rm import e1rm
from .errors import RepsError
from .program import (active_deloads, deload_covers, get_rotation,
                      lift_muscles, parse_active_split_days, read_priorities,
                      read_split, rules_with_confirm, volume_block, weekly_volumes)
from .progression import format_target, latest as latest_progression, top_e1rm_by_date
from .records import personal_records
from .sessions import break_threshold, last_done, session_duration_min
from .signals import block_signals, build_signals
from .slots import next_slot, slot_of_session
from .weeks import monday_of, week_start_of, week_starts

NOTE_HOT_KEYWORDS = ("pain", "sleep", "sore", "injury")


def _pr_flags(c):
    """set id -> is_pr across the whole history, per exercise in (created, id) order."""
    flags: dict = {}
    for r in c.execute("SELECT DISTINCT exercise FROM sets").fetchall():
        rows = c.execute(
            "SELECT id, weight, reps, created FROM sets WHERE exercise = ? ORDER BY created, id",
            (r["exercise"],)).fetchall()
        flags.update(personal_records([dict(s) for s in rows]))
    return flags


def _set_dates(c):
    return {r["id"]: r["date"] for r in
            c.execute("SELECT s.id, w.date FROM sets s JOIN workouts w ON w.id = s.workout_id").fetchall()}


def lifts_view(c, as_of, constants, prog, goals_by_ex, autoreg, priorities, comparisons):
    lifts = []
    for r in c.execute("SELECT exercise, COUNT(*) n FROM sets GROUP BY exercise ORDER BY exercise").fetchall():
        ex = r["exercise"]
        rows = c.execute(
            "SELECT s.id, s.weight, s.reps, s.created, w.date, w.id AS workout_id FROM sets s "
            "JOIN workouts w ON w.id = s.workout_id WHERE s.exercise = ? ORDER BY s.created, s.id",
            (ex,)).fetchall()
        hist = [dict(s) for s in rows]
        pr = personal_records(hist)
        cap = constants.thresholds.e1rm_cap_reps
        by_day: dict = {}
        for s in hist:
            try:
                ev = e1rm(s["weight"], s["reps"])
            except Exception:
                # Corrupt row: chart position unknown, never a PR input.
                continue
            d = s["date"]
            if d not in by_day or ev > by_day[d]["e1rm"]:
                by_day[d] = {"date": d, "workout_id": s["workout_id"], "weight": s["weight"],
                             "reps": s["reps"], "e1rm": round(ev, 1), "set_id": s["id"]}
        sessions = []
        running = None
        for d in sorted(by_day):
            b = by_day[d]
            non_counting = b["reps"] > cap
            sessions.append({"date": d, "workout_id": b["workout_id"], "weight": b["weight"],
                             "reps": b["reps"], "e1rm": b["e1rm"], "is_pr": pr.get(b["set_id"], False),
                             "delta_e1rm": round(b["e1rm"] - running, 1) if running is not None else None,
                             "non_counting": non_counting})
            # Running best tracks counting sets only: a 13+ rep day never
            # becomes the baseline a heavy day must beat (or vice versa).
            if not non_counting:
                running = max(running, b["e1rm"]) if running is not None else b["e1rm"]
        counting_hist = [s for s in hist if s["reps"] <= cap]
        pool = counting_hist or hist
        best_row = max(pool, key=lambda s: e1rm(s["weight"], s["reps"]))
        best_ev = e1rm(best_row["weight"], best_row["reps"])
        last_row = hist[-1]
        last_pr = next((s["date"] for s in reversed(hist) if pr.get(s["id"])), None)
        muscles = lift_muscles(c, ex) or []
        notes = [n["note"] for n in c.execute(
            "SELECT note FROM movement_note WHERE exercise = ? ORDER BY id", (ex,)).fetchall()]
        p = prog.get(ex)
        tags: list[str] = []
        marks: list[dict] = []
        if ex in goals_by_ex:
            tags.append("goal")
            marks.append({"kind": "goal", "payload": {"goal_id": goals_by_ex[ex]}})
        comparison = comparisons.get(ex)
        if comparison and comparison["slipping"]:
            tags.append("slipping")
            marks.append({"kind": "slipping", "payload": {"drops_pct": ",".join(
                str(v) for v in comparison["slipping"])}})
        elif comparison and comparison["stalling"]:
            tags.append("stalling")
            marks.append({"kind": "stalling", "payload": {}})
        focus_muscles = [m for m in muscles
                         if priorities.get(m, {}).get("tier") == "priority"]
        if focus_muscles:
            tags.append("focus")
            marks.append({"kind": "focus", "payload": {"muscles": ",".join(sorted(focus_muscles))}})
        auto_reason = ("miss" if any(m["exercise"] == ex for m in autoreg.get("miss_streaks", []))
                       else "drop" if any(d["exercise"] == ex for d in autoreg.get("drop_watch", []))
                       else None)
        if auto_reason:
            tags.append("autoreg")
            marks.append({"kind": "autoreg", "payload": {"reason": auto_reason}})
        grouped_muscles = sorted(mu for mu, members in autoreg.get("grouped", {}).items()
                                 if ex in members)
        if grouped_muscles:
            tags.append("grouped")
            marks.append({"kind": "grouped", "payload": {"muscles": ",".join(grouped_muscles)}})
        lifts.append({
            "exercise": ex, "muscles": muscles, "notes": notes, "sessions": sessions,
            "best": {"weight": best_row["weight"], "reps": best_row["reps"],
                     "e1rm": round(best_ev, 1), "date": best_row["date"]},
            "last": {"weight": last_row["weight"], "reps": last_row["reps"],
                     "date": last_row["date"]},
            "last_pr_date": last_pr,
            "days_since_pr": (date.fromisoformat(as_of) - date.fromisoformat(last_pr)).days
            if last_pr else None,
            "progression": {"verdict": p["verdict"], "next": format_target(p["next_weight"], p["next_reps"]),
                            "next_weight": p["next_weight"], "next_reps": p["next_reps"],
                            "next_e1rm": round(e1rm(p["next_weight"], p["next_reps"]), 1),
                            "direction": p["direction"], "note": p["note"]} if p else None,
            "goal_id": goals_by_ex.get(ex),
            "tags": tags, "marks": marks,
            "sets_count": r["n"],
        })
    by_sets = sorted(lifts, key=lambda l: (-l.pop("sets_count"), l["exercise"]))
    for i, l in enumerate(by_sets):
        l["rank_default"] = i
    order = {"goal": 0, "slipping": 1, "stalling": 2, "autoreg": 3, "focus": 4}
    for i, l in enumerate(sorted(
            lifts, key=lambda l: (min([order[t] for t in l["tags"] if t in order], default=5),
                                  l["rank_default"]))):
        l["rank_attention"] = i
    return sorted(lifts, key=lambda l: l["exercise"])


def muscles_view(c, priorities, autoreg, volume):
    cutoff = volume["starts"][0] if volume["starts"] else volume["through"]
    per_ex_muscle: dict = {}
    for r in c.execute(
            "SELECT s.exercise, sm.muscle, COUNT(*) n FROM sets s "
            "JOIN workouts w ON w.id = s.workout_id JOIN set_muscle sm ON sm.set_id = s.id "
            "WHERE w.status = 'done' AND w.date BETWEEN ? AND ? GROUP BY s.exercise, sm.muscle",
            (cutoff, volume["through"])).fetchall():
        per_ex_muscle.setdefault(r["muscle"], []).append((r["exercise"], r["n"]))
    out = []
    for muscle, entry in volume["muscles"].items():
        total = sum(n for _, n in per_ex_muscle.get(muscle, []))
        share = [{"exercise": ex, "sets": n, "share": round(n / total, 3) if total else 0.0}
                 for ex, n in sorted(per_ex_muscle.get(muscle, []), key=lambda e: -e[1])]
        out.append({
            "muscle": muscle,
            "bands": {name: entry[name] for name in ("mev", "mav", "mrv")},
            "rotation_sets": entry["rotation_sets"], "status": entry["status"],
            "planned_sets": entry["planned_sets"],
            "tier": priorities.get(muscle, {}).get("tier", "maintain"),
            "grouped": sorted(autoreg.get("grouped", {}).get(muscle, [])),
            "lift_share": share,
            "avg_recent": entry["avg_recent"],
        })
    return out


def sessions_view(c, flags):
    from .history import list_changes, split_map_at

    out = []
    program_history = list_changes("program", c=c)
    history = [dict(r) for r in
               c.execute("SELECT scope, subject, set_on, cleared_on FROM deload_state").fetchall()]
    for w in c.execute("SELECT * FROM workouts ORDER BY date, id").fetchall():
        rows = c.execute("SELECT * FROM sets WHERE workout_id = ? ORDER BY id", (w["id"],)).fetchall()
        ex_order: list[str] = []
        by_ex: dict = {}
        for s in rows:
            by_ex.setdefault(s["exercise"], []).append(s)
            if s["exercise"] not in ex_order:
                ex_order.append(s["exercise"])
        days = split_map_at(program_history, w["date"], c)
        match = slot_of_session(ex_order, days, w["split_day"])
        exercises = []
        at_date = [d for d in history
                   if d["set_on"] <= w["date"]
                   and (d["cleared_on"] is None or d["cleared_on"] > w["date"])]
        for n0, ex in enumerate(ex_order):
            sets = []
            for i, s in enumerate(by_ex[ex], 1):
                ev = e1rm(s["weight"], s["reps"])
                sets.append({"n": i, "w": s["weight"], "r": s["reps"],
                             "e": round(ev, 1), "pr": bool(flags.get(s["id"], False)),
                             "note": s["note"]})
            exercises.append({"exercise": ex,
                              "deload": bool(deload_covers(at_date, ex, days)),
                              "sets": sets})
        out.append({"date": w["date"], "workout_id": w["id"], "status": w["status"],
                    "slot_label": match["day"], "notes": w["notes"], "exercises": exercises,
                    "duration_min": session_duration_min(
                        [s["created"] for s in rows],
                        w["reported_duration_min"] if w["status"] == "done" else None,
                    )})
    return out


def status_view(sessions, as_of, break_threshold):
    today = [s for s in sessions if s["date"] == as_of]
    trained = sorted(s["date"] for s in sessions if s["exercises"])
    last = trained[-1] if trained else None
    gap = (date.fromisoformat(as_of) - date.fromisoformat(last)).days if last else None
    on_break = bool(gap is not None and gap >= break_threshold)
    return {"open_today": any(s["status"] == "open" for s in today),
            "rest_today": bool(sessions) and not any(s["exercises"] or s["status"] == "open" for s in today),
            "last_trained": last, "break_days": gap if on_break else None,
            "on_break": on_break}


def calendar_view(c, sessions, as_of, rotation, anchor, break_threshold):
    from .adherence import (_classify_one, _recorded_days_by_date, _trained_by_date,
                            expected_day, match_day, schedule_shifts)
    from .program import parse_active_split_days
    if not sessions:
        return []
    first = min(s["date"] for s in sessions)
    d0 = date.fromisoformat(first)
    d1 = date.fromisoformat(as_of)
    trained_map = _trained_by_date(c, min(first, anchor["date"]) if anchor else first, as_of)
    shifts = schedule_shifts(rotation, anchor, trained_map, first, as_of) if (anchor and rotation) else {}
    day_map = parse_active_split_days(c) if (anchor and rotation) else {}
    recorded = _recorded_days_by_date(c, first, as_of) if anchor and rotation else {}
    by_date = {s["date"]: s for s in sessions if s["exercises"]}
    rest_notes = {s["date"]: s["notes"] for s in sessions if s["status"] == "rest" and s["notes"]}
    days = []
    step = d0
    prev = None
    while step <= d1:
        iso = step.isoformat()
        sess = by_date.get(iso)
        status = expected = None
        if anchor and rotation:
            exp = expected_day(rotation, anchor, iso, shifts.get(iso, 0))
            trained = trained_map.get(iso, set())
            matched = match_day(c, trained, day_map, recorded.get(iso))
            verdict = _classify_one(iso, exp, trained, matched)
            status, expected = verdict["status"], verdict["expected"]
        kind = "trained" if sess else "rest"
        gap = (step - date.fromisoformat(prev)).days if prev else 0
        lines: list[str] = []
        if sess:
            shown = 0
            for ex in sess["exercises"]:
                for s in ex["sets"]:
                    if shown < 8:
                        lines.append(f"{ex['exercise']} {s['w']:g}x{s['r']}"
                                     + (" (PR)" if s["pr"] else ""))
                        shown += 1
            total = sum(len(ex["sets"]) for ex in sess["exercises"])
            if total > shown:
                lines.append(f"+{total - shown} more sets")
        else:
            lines.append("rest")
            if iso in rest_notes:
                lines.append(rest_notes[iso])
        days.append({"date": iso, "kind": kind,
                     "slot_label": sess["slot_label"] if sess else None,
                     "has_pr": bool(sess and any(s["pr"] for ex in sess["exercises"]
                                              for s in ex["sets"])),
                     "break_after_gap": prev is not None and gap >= break_threshold,
                     "adherence_status": status, "expected": expected,
                     "hover": {"lines": lines}})
        if iso in by_date:
            prev = iso
        step = date.fromordinal(step.toordinal() + 1)
    return days


def bodyweight_view(c, avg_days, gap_days, since=None, through=None):
    rows = c.execute(
        "SELECT date, kg FROM bodyweight WHERE (? IS NULL OR date >= ?) "
        "AND (? IS NULL OR date <= ?) ORDER BY date, id", (since, since, through, through),
    ).fetchall()
    # Sliding window over distinct dates with prefix sums: O(n). The window
    # depends only on the date (same-date rows share it), so per-date averages
    # are computed once. Previously every row rescanned every row (O(n^2))
    # with a fromisoformat parse per pair.
    by_date: dict = {}
    for r in rows:
        by_date.setdefault(r["date"], []).append(r["kg"])
    dates = sorted(by_date)
    ords = [date.fromisoformat(d).toordinal() for d in dates]
    prefix_n = [0]
    prefix_kg = [0.0]
    for d in dates:
        prefix_n.append(prefix_n[-1] + len(by_date[d]))
        prefix_kg.append(prefix_kg[-1] + sum(by_date[d]))
    avg_of: dict = {}
    lo = 0
    for i, d in enumerate(dates):
        while ords[i] - ords[lo] >= avg_days:
            lo += 1
        n = prefix_n[i + 1] - prefix_n[lo]
        avg_of[d] = round((prefix_kg[i + 1] - prefix_kg[lo]) / n, 1) if n else None
    out = []
    prev = None
    for r in rows:
        d = date.fromisoformat(r["date"])
        gap_before = (d - date.fromisoformat(prev)).days if prev else None
        out.append({"date": r["date"], "kg": r["kg"],
                    "avg7": avg_of[r["date"]],
                    "gap_before": gap_before,
                    "gap": bool(gap_before is not None and gap_before > gap_days)})
        prev = r["date"]
    return out


def program_view(c, rotation, anchor, priorities):
    focus = {m for m, p in priorities.items() if p.get("tier") == "priority"}
    from .program import slot_rows as _slot_rows
    day_rows: dict = {}
    for r in _slot_rows(c, "active"):
        day_rows.setdefault(r["day"], []).append(r)
    order = [d for d in rotation if d in day_rows] + sorted(d for d in day_rows if d not in rotation)
    days = []
    for day in order:
        slots = []
        seen: list[str] = []
        for r in sorted(day_rows[day], key=lambda x: x["slot"]):
            moves = r["moves"]
            uniq: list[str] = []
            for m in moves:
                for mu in lift_muscles(c, m) or []:
                    if mu not in uniq:
                        uniq.append(mu)
            slots.append({"slot": r["slot"], "moves": moves, "sets": r["sets"],
                          "muscles": uniq, "focus": [m for m in uniq if m in focus]})
            for m in uniq:
                if m not in seen:
                    seen.append(m)
        days.append({"day": day, "muscles": seen, "slots": slots})
    return {"rotation": rotation,
            "anchor": {"date": anchor["date"], "index": anchor["index"]} if anchor else None,
            "days": days}


def next_up_view(c, prog):
    last = last_done(c)
    if not last:
        return {"day": None, "basis": "no history", "rows": [],
                "empty": "log a session and the next slot appears here"}
    days = parse_active_split_days(c)
    trained = [r["exercise"] for r in c.execute(
        "SELECT DISTINCT exercise FROM sets WHERE workout_id = ?", (last["id"],)).fetchall()]
    match = slot_of_session(trained, days, last["split_day"])
    if match["day"] is None:
        return {"day": None, "basis": "last session is ambiguous", "rows": [],
                "empty": "log a session and the next slot appears here"}
    rotation = get_rotation(c)
    nxt = next_slot(match["day"], rotation)
    if nxt["day"] is None or not days.get(nxt["day"]):
        if not days:
            return {"day": None, "basis": nxt["basis"], "rows": [],
                    "empty": "no program synced yet"}
        return {"day": None, "basis": nxt["basis"], "rows": [],
                "empty": "log a session and the next slot appears here"}
    rows = []
    for m in days[nxt["day"]]:
        last_hit = c.execute(
            "SELECT s.weight, s.reps, w.date FROM sets s JOIN workouts w ON w.id = s.workout_id "
            "WHERE s.exercise = ? ORDER BY w.date DESC, s.id ASC LIMIT 1", (m,)).fetchone()
        p = prog.get(m)
        rows.append({"movement": m,
                     "last": {"weight": last_hit["weight"], "reps": last_hit["reps"],
                              "date": last_hit["date"]} if last_hit else None,
                     "target": format_target(p["next_weight"], p["next_reps"]) if p else None})
    return {"day": nxt["day"], "basis": nxt["basis"], "rows": rows, "empty": None}


def goals_view(c, prog):
    from .goals import goal_progress
    out = []
    for g in c.execute("SELECT * FROM goals WHERE status = 'active' ORDER BY deadline").fetchall():
        gd = dict(g)
        p = goal_progress(c, gd)
        actuals = p["actuals"]
        percent = None
        if actuals and p["checkpoints"]:
            span = g["target_e1rm"] - p["checkpoints"][0]
            if span > 0:
                percent = max(0.0, min(100.0, round(
                    (actuals[-1]["e1rm"] - p["checkpoints"][0]) / span * 100, 1)))
        tops: dict = {}
        for day, ev, _notes, _created in top_e1rm_by_date(c, g["exercise"]):
            row = c.execute(
                "SELECT s.weight, s.reps FROM sets s JOIN workouts w ON w.id = s.workout_id "
                "WHERE s.exercise = ? AND w.date = ? ORDER BY e1rm(s.weight, s.reps) DESC LIMIT 1",
                (g["exercise"], day)).fetchone()
            if row:
                tops[day] = {"weight": row["weight"], "reps": row["reps"]}
        out.append({"id": g["id"], "exercise": g["exercise"], "target_e1rm": g["target_e1rm"],
                    "target_desc": g["target_desc"], "deadline": g["deadline"],
                    "status": g["status"], "created": g["created"],
                    "checkpoints": p["checkpoints"], "completed": p["completed"],
                    "actuals": p["actuals"], "consecutive_misses": p["consecutive_misses"],
                    "on_track": p["on_track"], "remaining": p["remaining"],
                    "slippage": p["slippage"], "next_checkpoint": p["next_checkpoint"],
                    "percent": percent, "top_by_date": tops})
    _ = prog
    return out


def adherence_view(c, snap=None):
    snap = adherence_snapshot(c) if snap is None else snap
    if not snap:
        return None
    weeks: dict = {}
    for d in snap["days"]:
        key = week_start_of(d["date"])
        w = weeks.setdefault(key, {"week_start": key, "trained": 0, "expected": 0})
        if d["expected"].lower() != "rest":
            w["expected"] += 1
        if d["status"] in ("done", "swapped"):
            w["trained"] += 1
    snap["weeks"] = [weeks[k] for k in sorted(weeks)]
    return snap


def _fmt_d(dstr):
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    return f"{months[int(dstr[5:7]) - 1]} {int(dstr[8:10])}"


def _fmt_num(v):
    if v is None:
        return "not set"
    return str(round(v)) if v >= 100 else f"{v:.1f}"


def _human_name(name):
    return (name or "").title()


def _out(title, summary, impact="", exercises=None, muscles=None, days=None):
    return {"title": title, "summary": summary, "impact": impact,
            "affects_exercises": exercises or [], "affects_muscles": muscles or [],
            "affects_days": days or []}


def _describe_program(event, c):
    from .program import lift_muscles, parse_movements

    subject, before, after = event["subject"], event["before"], event["after"]
    day = subject.partition(":")[2] or subject
    b_slots = {s["slot"]: s for s in before.get("slots") or []}
    a_slots = {s["slot"]: s for s in after.get("slots") or []}
    if not b_slots and a_slots:
        n = len(a_slots)
        noun = "exercise" if n == 1 else "exercises"
        summary = f"recorded {n} {noun} starting {_fmt_d(event['date'])}"
        impact = (f"This starts the history for {day} from {_fmt_d(event['date'])}. "
                  f"Nothing changed in the gym, it just records what you were already doing.")
        exercises = sorted({m for s in a_slots.values()
                            for m in parse_movements(s["movements"])})
        muscles = sorted({mu for m in exercises for mu in lift_muscles(c, m) or []})
        return _out(f"{day} recorded", summary, impact, exercises, muscles, [day])
    diffs = [slot_diff_text(b_slots.get(k), a_slots.get(k))
             for k in sorted(set(b_slots) | set(a_slots))]
    diffs = [d for d in diffs if d]
    summary = "; ".join(diffs[:2]) + ("; ..." if len(diffs) > 2 else "") \
        or "no slot changes"
    impact = (f"Applies to {day} from {_fmt_d(event['date'])} onward. "
              f"Before and after below show the full day.")
    exercises = sorted({m for s in list(b_slots.values()) + list(a_slots.values())
                        for m in parse_movements(s["movements"])})
    muscles = sorted({mu for m in exercises for mu in lift_muscles(c, m) or []})
    return _out(f"{day} changed", summary, impact, exercises, muscles, [day])


def _describe_priority(event, c):
    subject, before, after = event["subject"], event["before"], event["after"]
    before_t = before.get("tier") or "not set"
    after_t = after.get("tier") or "not set"
    follow = {"priority": "It gets first call on extra sets.",
              "maintain": "It stays in the plan at normal volume.",
              "deprioritize": "It stays in the plan at lower volume.",
              "not set": "It falls back to normal volume."}
    impact = follow.get(after.get("tier") or "not set", "")
    return _out(f"{_human_name(subject)} priority changed",
                f"was {before_t}, now {after_t}", impact, muscles=[subject])


def _describe_goal(event, c):
    from .program import lift_muscles

    subject, before, after = event["subject"], event["before"], event["after"]
    exercise = after.get("exercise") or before.get("exercise") or subject
    action = after.get("action") or "changed"
    muscles = lift_muscles(c, exercise) or []
    if action == "add":
        summary = (f"target {_fmt_num(after.get('target_e1rm'))} e1RM"
                   + (f" by {_fmt_d(after['deadline'])}" if after.get("deadline") else ""))
        impact = "Progress toward this shows on the goal chart. Past sessions stay as logged."
        return _out(f"{_human_name(exercise)} goal set", summary, impact, [exercise], muscles)
    if action == "drop":
        summary = (f"was {_fmt_num(before.get('target_e1rm'))} e1RM"
                   + (f" by {_fmt_d(before['deadline'])}" if before.get("deadline") else ""))
        impact = "No longer chasing this. Past sessions stay as they were."
        return _out(f"{_human_name(exercise)} goal dropped", summary, impact, [exercise], muscles)
    parts = []
    if before.get("target_e1rm") != after.get("target_e1rm"):
        parts.append(f"{_fmt_num(before.get('target_e1rm'))} -> "
                     f"{_fmt_num(after.get('target_e1rm'))} e1RM")
    if before.get("deadline") != after.get("deadline"):
        old = _fmt_d(before["deadline"]) if before.get("deadline") else "not set"
        new = _fmt_d(after["deadline"]) if after.get("deadline") else "not set"
        parts.append(f"by {old} -> by {new}")
    if action == "rewrite" and not parts:
        parts.append("trajectory recut")
    impact = "Future checkpoints follow the new numbers. Past results keep the old targets."
    return _out(f"{_human_name(exercise)} goal revised", "; ".join(parts), impact,
                [exercise], muscles)


def _describe_deload(event, c):
    from .program import day_movements, lift_muscles

    subject, after = event["subject"], event["after"]
    scope, _, name = subject.partition(":")
    if scope == "lift":
        out = _out("", "", "", [name], lift_muscles(c, name) or [], [])
    else:
        moves = day_movements(name) or []
        muscles = sorted({mu for m in moves for mu in lift_muscles(c, m) or []})
        out = _out("", "", "", moves, muscles, [name])
    if after.get("action") == "clear":
        return {**out, "title": f"{_human_name(name)} deload cleared",
                "summary": "full volume resumed",
                "impact": "Normal volume from here on. Trajectories resume after."}
    return {**out, "title": f"{_human_name(name)} deload started",
            "summary": "training volume down until cleared",
            "impact": "Affected sessions run lighter until this clears."}


def _describe_rule(event, c):
    from .program import lift_muscles

    before, after = event["before"], event["after"]
    action = after.get("action") or "changed"
    text = after.get("text") or before.get("text") or ""
    summary = text if len(text) <= 80 else text[:77] + "..."
    subj = (after.get("subject") or "").lower()
    exercises = [r["exercise"] for r in c.execute("SELECT exercise FROM lift").fetchall()]
    if subj in exercises:
        out = _out("", summary, "", [subj], lift_muscles(c, subj) or [])
    else:
        from .constants import load_constants
        out = _out("", summary, "", [], [subj] if subj in load_constants().muscles else [])
    titles = {"add": "Coaching note added", "archive": "Coaching note archived",
              "extend": "Coaching note extended"}
    impacts = {"add": "The app follows this from now on.",
               "archive": "The app stops following this.",
               "extend": "This stays in effect longer."}
    return {**out, "title": titles.get(action, f"Coaching note {action}"),
            "impact": impacts.get(action, "")}


def _describe_rotation(event, c):
    _ = c
    subject, before, after = event["subject"], event["before"], event["after"]
    if subject == "anchor":
        when = _fmt_d(after["anchor_date"]) if after.get("anchor_date") else "no date"
        if not after.get("anchor_date"):
            return _out("Schedule counting cleared", "no start date",
                        "Planned days have no start to line up from until this is set again.")
        if not before.get("anchor_date"):
            return _out("Schedule counting started", f"counting from {when}",
                        f"Planned days line up from {when} onward. "
                        f"The reason below names the sessions this was checked against.")
        return _out("Schedule counting restarted", f"counting from {when}",
                    f"Planned days line up from {when} onward. "
                    f"The reason below names the sessions this was checked against.")
    fmt = lambda rot: " / ".join(d if d is not None else "rest" for d in rot or [])
    if not before.get("rotation"):
        return _out("Training week order recorded",
                    f"week order is {fmt(after.get('rotation'))}",
                    f"Planned days follow this order from {_fmt_d(event['date'])} onward.")
    return _out("Training week order updated",
                f"{fmt(before.get('rotation'))} to {fmt(after.get('rotation'))}",
                "Future weeks follow the new order. Past sessions stay as logged.")


def describe_change(event, c):
    """Read-model projection of one state transition: human title, one-line
    before/after summary, plain language effect on training, and affected
    lifts/muscles/days for chart relevance.
    Titles, summaries, and impacts render verbatim in the dashboard; the
    envelopes stay available for the expandable detail. One describer per
    domain, dispatched like history's revert appliers; names stay lowercase
    except display titles.
    """
    describer = {"program": _describe_program, "priority": _describe_priority,
                 "goal": _describe_goal, "deload": _describe_deload,
                 "rule": _describe_rule, "rotation": _describe_rotation}[event["domain"]]
    return describer(event, c)


def history_view(c):
    """Dashboard read model over state_change: described events (oldest
    first) plus coverage dates. Fully reconstructed per-date states live in
    history_states_view, served on demand, not in the snapshot."""
    from .history import coverage, list_changes
    from .observations import observation_defs
    from .vocab import HistoryDomain, values

    events = []
    for domain in values(HistoryDomain):
        events.extend(list_changes(domain))
    events.sort(key=lambda e: (e["date"], e["sequence"], e["id"]))
    described = []
    for e in events:
        described.append({**e, **describe_change(e, c)})
    return {"events": described, "coverage": coverage(),
            "defs": observation_defs()}


def history_states_view(c):
    """One backend-folded training state per event date, for on-demand
    historical queries. Never every possible date: the dashboard selects the
    bundle at the latest event date at or before the requested as-of date."""
    from .history import list_changes, training_state_at
    from .vocab import HistoryDomain, values

    dates = set()
    for domain in values(HistoryDomain):
        dates.update(ch["date"] for ch in list_changes(domain))
    return {"exported": datetime.now().isoformat(timespec="seconds"),
            "states": [training_state_at(d) for d in sorted(dates)]}


def recent_notes_view(c, count):
    noted: dict = {}
    for w in c.execute("SELECT date, notes FROM workouts WHERE notes != '' ORDER BY date, id").fetchall():
        noted[w["date"]] = w["notes"]
    set_dates = _set_dates(c)
    for s in c.execute("SELECT id, exercise, note FROM sets WHERE note != '' ORDER BY created, id").fetchall():
        d = set_dates.get(s["id"], "")
        if d:
            noted[d] = (noted[d] + " / " if d in noted else "") + f"{s['exercise']}: {s['note'].strip()}"
    out = []
    for d in sorted(noted)[-count:]:
        low = noted[d].lower()
        out.append({"date": d, "text": _fmt_d(d) + ": " + noted[d],
                    "hot": any(k in low for k in NOTE_HOT_KEYWORDS)})
    return out


def _split_moves(text):
    # Single splitter owner is program.parse_movements (SSOT); history rows
    # store the slot content as immutable TEXT, this is the read-model projection.
    from .program import parse_movements
    return parse_movements(text)


def _rotation_window(volume):
    return {k: volume[k] for k in ("rotation_days", "starts", "through")}


def _block_snapshot(c, block, comparisons, as_of, constants, priorities, autoreg, live_volume,
                    rotation_history):
    from .history import value_at
    from .observations import observe

    start = date.fromisoformat(block["start_date"])
    through = block["end_date"] or as_of
    end = date.fromisoformat(through)
    rotation = (get_rotation(c) if block["end_date"] is None else
                value_at(rotation_history, block["start_date"], "rotation"))
    volume = volume_block(c, end, since=block["start_date"], rotation=rotation or [])
    for muscle, value in volume["muscles"].items():
        value["planned_sets"] = (live_volume["muscles"][muscle]["planned_sets"]
                                 if block["end_date"] is None else None)
    monday = monday_of(start)
    count = (monday_of(end) - monday).days // timedelta(weeks=1).days + 1
    starts = [monday + timedelta(weeks=i) for i in range(count)]
    weekly = weekly_volumes(c, constants.muscles, starts, since=block["start_date"],
                            through=through)
    thresholds = constants.thresholds
    scoped_adherence = None
    try:
        result = observe("adherence_summary", "", block["start_date"], through)["result"]
    except RepsError:
        pass
    else:
        verdicts = [entry for entry in result["verdicts"] if entry["status"] != "unknown"]
        if verdicts:
            scoped_adherence = adherence_view(c, {
                "anchor": None, "days": verdicts, "drift": False, "drift_days": 0,
                "drift_threshold": thresholds.adherence_drift_days,
            })
    first = volume["starts"][0]
    weigh_ins = bodyweight_view(c, thresholds.bodyweight_avg_days, thresholds.bodyweight_gap_days,
                               block["start_date"], through)
    weight = (bodyweight_summary(weigh_ins, start, end, volume["rotation_days"])
              if block["end_date"] else None)
    return {
        **block, "lifts": comparisons,
        "muscles": muscles_view(c, priorities, autoreg if block["end_date"] is None else {}, volume),
        "rotation_volume": _rotation_window(volume),
        "volume_history": {"week_starts": [d.isoformat() for d in starts], "by_muscle": weekly},
        "partial_rotations": [first] if first < block["start_date"] else [],
        "partial_weeks": [d.isoformat() for d in starts
                          if d < start or d + timedelta(weeks=1, days=-1) > end],
        "bodyweight": weigh_ins,
        "bodyweight_summary": weight,
        "signals": block_signals(c, block, comparisons, rotation or []) if block["end_date"] else [],
        "adherence": scoped_adherence,
    }


def build_views(c):
    """Assemble the full v2 snapshot payload (unvalidated)."""
    constants = load_constants()
    as_of = date.today().isoformat()
    rotation = get_rotation(c)
    anchor = None
    try:
        from .adherence import get_anchor
        anchor = get_anchor(c)
    except (RepsError, ValueError):
        anchor = None
    current = current_block(c, as_of)
    comparisons = lift_comparisons(c)
    prog = latest_progression(c, since=current["start_date"]) if current else {}
    goals_active = [dict(g) for g in
                    c.execute("SELECT * FROM goals WHERE status = 'active' ORDER BY deadline").fetchall()]
    goals_by_ex = {g["exercise"]: g["id"] for g in goals_active}
    priorities = read_priorities(c)
    autoreg = autoreg_block(c)
    volume = volume_block(c, date.fromisoformat(as_of))
    starts = week_starts(constants.thresholds.volume_window_weeks, date.fromisoformat(as_of))
    weekly = weekly_volumes(c, constants.muscles, [date.fromisoformat(s) for s in starts])
    flags = _pr_flags(c)
    sessions = sessions_view(c, flags)
    gap_threshold = break_threshold()
    goals = goals_view(c, prog)
    hist = history_view(c)
    from .history import list_changes
    rotation_history = list_changes("rotation", "rotation", c=c)
    blocks = [_block_snapshot(c, b, comparisons.get(b["id"], {}), as_of, constants,
                              priorities, autoreg, volume, rotation_history)
              for b in blocks_view(c)]
    snap = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "exported": datetime.now().isoformat(timespec="seconds"),
        "as_of": as_of,
        "constants": constants.model_dump(),
        "blocks": blocks,
        "lifts": lifts_view(c, as_of, constants, prog, goals_by_ex, autoreg, priorities,
                            comparisons.get(current["id"], {}) if current else {}),
        "muscles": muscles_view(c, priorities, autoreg, volume),
        "sessions": sessions,
        "calendar": calendar_view(c, sessions, as_of, rotation, anchor, gap_threshold),
        "status": status_view(sessions, as_of, gap_threshold),
        "volume_history": {"week_starts": starts, "by_muscle": weekly},
        "rotation_volume": _rotation_window(volume),
        "bodyweight": bodyweight_view(c, constants.thresholds.bodyweight_avg_days,
                                       constants.thresholds.bodyweight_gap_days),
        "program": program_view(c, rotation, anchor, priorities),
        "next_up": next_up_view(c, prog),
        "goals": goals,
        "adherence": adherence_view(c),
        "signals": [dict(s) for s in build_signals(c, auto=autoreg)],
        "recent_notes": recent_notes_view(c, constants.thresholds.recent_notes_count),
        "rules": rules_with_confirm(c),
        "flags": [dict(r) for r in
                  c.execute("SELECT * FROM flags WHERE consumed_at IS NULL ORDER BY id").fetchall()],
        "deload": [dict(r) for r in active_deloads(c)],
        "priority": priorities,
        "autoreg": {**autoreg, "holds": [
            {**h, "moves": _split_moves(h["movements"])} for h in autoreg.get("holds", [])]},
        "autoreg_changes": [{
            **dict(r),
            "before_moves": _split_moves(r["before_movements"]),
            "after_moves": _split_moves(r["after_movements"])} for r in c.execute(
            "SELECT id, date, action, day, slot, before_movements, before_sets, "
            "after_movements, after_sets, evidence, reverted_on FROM autoreg_changes "
            "ORDER BY id DESC LIMIT 20").fetchall()],
        "history": hist["events"],
        "history_coverage": hist["coverage"],
        "observation_defs": hist["defs"],
    }
    return snap
