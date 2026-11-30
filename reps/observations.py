# SSOT owner: deterministic observations (semantic, temporal reads derived from
# durable facts and state-change history). Consumers: MCP observe tool, agent
# reasoning. Interpretations stay at the agent layer; everything here is
# reproducible from underlying state.

"""Semantic observations over a time range.

One shared interface: observe(metric, subject, since, until). Metric is a
closed ObserveMetric vocabulary; adding a metric means adding an enum value
and one computation, not a new tool. A metric that genuinely needs required
parameters beyond (subject, since, until) gets its own tool instead of
stretching this one.
"""

from datetime import date, timedelta

from .constants import canon_muscle_name, load_constants
from .db import conn
from .errors import RepsError
from .vocab import ObserveMetric, values


def _check_metric(metric):
    if metric not in values(ObserveMetric):
        raise RepsError(f"metric must be one of {', '.join(values(ObserveMetric))}")
    return metric


def _check_day(day, name):
    try:
        return date.fromisoformat(day).isoformat()
    except (ValueError, TypeError):
        raise RepsError(f"{name} must be YYYY-MM-DD")


def _range(since, until):
    from .constants import load_constants as _lc
    try:
        max_days = 366
    except Exception:
        max_days = 366
    today = date.today().isoformat()
    since = _check_day(since, "since") if since else (date.today() - timedelta(days=90)).isoformat()
    until = _check_day(until, "until") if until else today
    if since > until:
        raise RepsError("since must not be after until")
    span = (date.fromisoformat(until) - date.fromisoformat(since)).days
    if span > max_days:
        raise RepsError(f"range is {span} days, over the {max_days}-day cap; narrow since/until or page the query")
    return since, until


def _wrap(metric, subject, since, until, result, sources, definition, based_on):
    return {"metric": metric, "subject": subject, "since": since, "until": until,
            "result": result,
            "provenance": {"sources": sources, "definition": definition,
                           "based_on": based_on}}


# Backend-owned definitions and provenance for every observation metric.
# The dashboard renders definition and based_on verbatim (Provenance
# disclosure) instead of restating them; each observe() implementation below
# reads its own entry, so the strings exist exactly once. sources stay as
# the raw audit trail, based_on is the plain language the dashboard shows.
_OBSERVATION_DEFS = {
    "lift_trend": {
        "subject_kind": "exercise, like bench",
        "sources": ["sets", "workouts"],
        "based_on": ["your logged sets"],
        "definition": "Your best set each training day, as estimated one rep max. "
                      "Change compares the last day in range to the first, "
                      "best is the highest day.",
    },
    "muscle_volume": {
        "subject_kind": "muscle (blank means all tracked muscles)",
        "sources": ["sets", "set_muscle", "workouts"],
        "based_on": ["your logged sets and muscle mapping"],
        "definition": "Working sets from completed workouts per muscle in range. "
                      "One set can count for several muscles. A rate per rotation uses "
                      "the current rotation length and requires a range at least that long.",
    },
    "program_activity": {
        "subject_kind": "training day, like Lower A (blank means every day)",
        "sources": ["state_change"],
        "based_on": ["your recorded program edits"],
        "definition": "Program edits recorded in range, with what each day looked "
                      "like before and after. Open an entry for the full detail.",
    },
    "goal_trajectory": {
        "subject_kind": "exercise with a goal, like bench",
        "sources": ["goals", "goal_checkpoints", "sets", "workouts", "state_change"],
        "based_on": ["your goals, logged sets, and recorded goal edits"],
        "definition": "Goal checkpoints as they stood at the end of the range, so "
                      "later rewrites do not move past results. Actuals inside the "
                      "range are marked.",
    },
    "adherence_summary": {
        "subject_kind": "training schedule (no subject needed)",
        "sources": ["workouts", "rotation", "rotation_anchor", "state_change"],
        "based_on": ["your logged sessions and the schedule in effect each day"],
        "definition": "Each date matched against the schedule in effect that day, "
                      "never today's schedule applied backward. Days with no "
                      "schedule yet read as unknown.",
    },
    "bodyweight_trend": {
        "subject_kind": "not needed",
        "sources": ["bodyweight"],
        "based_on": ["your weigh ins"],
        "definition": "Gym scale weigh ins in range. Change compares last to first.",
    },
}


def _def(metric):
    d = _OBSERVATION_DEFS[metric]
    return d["sources"], d["definition"], d["based_on"]


def observation_defs():
    """One entry per metric: subject kind plus the exact definition and
    sources observe() reports. The dashboard read model embeds these so the
    frontend never restates domain meaning."""
    return [{"metric": m, **_OBSERVATION_DEFS[m]} for m in values(ObserveMetric)]


def observe(metric, subject="", since="", until=""):
    """Compute one semantic observation over a date range."""
    _check_metric(metric)
    subject = (subject or "").strip()
    since, until = _range(since, until)
    impl = {"lift_trend": _lift_trend, "muscle_volume": _muscle_volume,
            "program_activity": _program_activity, "goal_trajectory": _goal_trajectory,
            "adherence_summary": _adherence_summary,
            "bodyweight_trend": _bodyweight_trend}[metric]
    return impl(subject, since, until)


def _lift_trend(subject, since, until):
    from .progression import top_e1rm_by_date

    exercise = subject.lower()
    if not exercise:
        raise RepsError("lift_trend needs a subject exercise")
    c = conn()
    if not c.execute("SELECT exercise FROM lift WHERE exercise = ?", (exercise,)).fetchone():
        raise RepsError(f"'{exercise}' is not a known lift")
    series = []
    for d, e, _notes, _created in top_e1rm_by_date(c, exercise):
        day = d[:10]
        if since <= day <= until:
            w, r = _top_set(c, exercise, day)
            series.append({"date": day, "e1rm": round(e, 1), "weight": w, "reps": r})
    if not series:
        result = {"exercise": exercise, "sessions": [], "sessions_count": 0,
                  "start_e1rm": None, "end_e1rm": None, "delta_e1rm": None,
                  "delta_pct": None, "best_e1rm": None}
    else:
        start, end = series[0]["e1rm"], series[-1]["e1rm"]
        best = max(s["e1rm"] for s in series)
        result = {"exercise": exercise, "sessions": series, "sessions_count": len(series),
                  "start_e1rm": start, "end_e1rm": end,
                  "delta_e1rm": round(end - start, 1),
                  "delta_pct": round((end - start) / start * 100, 1) if start else None,
                  "best_e1rm": best}
    return _wrap("lift_trend", exercise, since, until, result, *_def("lift_trend"))


def _top_set(c, exercise, day):
    row = c.execute("SELECT weight, reps FROM sets s JOIN workouts w ON w.id = s.workout_id "
                    "WHERE s.exercise = ? AND date(w.date) = ? "
                    "ORDER BY e1rm(weight, reps) DESC LIMIT 1", (exercise, day)).fetchone()
    return (row["weight"], row["reps"]) if row else (None, None)


def _muscle_volume(subject, since, until):
    c = conn()
    constants = load_constants()
    if subject:
        known = set(constants.muscles) | set(constants.untracked)
        hit = canon_muscle_name(subject.strip().lower(), known)
        muscle = hit or subject.strip().lower()
        if muscle not in constants.muscles:
            raise RepsError(f"'{subject}' is not a tracked muscle")
        muscles = [muscle]
    else:
        muscles = sorted(constants.muscles)
    from .program import get_rotation, muscle_set_counts, rotation_length_days

    counts = muscle_set_counts(c, since, until, completed_only=True)
    rotation_days = rotation_length_days(get_rotation(c))
    span_days = (date.fromisoformat(until) - date.fromisoformat(since)).days + 1
    totals = {m: sum(counts.get(m, {}).values()) for m in muscles}
    result = {"totals": totals,
              "total_sets": sum(totals.values()),
              "avg_per_day": {m: round(n / span_days, 2) for m, n in totals.items()},
              "avg_per_week": ({m: round(n / (span_days / 7), 1) for m, n in totals.items()}
                               if span_days >= 7 else None),
              "rotation_days": rotation_days,
              "avg_per_rotation": ({m: round(n * rotation_days / span_days, 1) for m, n in totals.items()}
                                   if span_days >= rotation_days else None),
              "span_days": span_days}
    return _wrap("muscle_volume", subject, since, until, result, *_def("muscle_volume"))


def _program_activity(subject, since, until):
    from .history import list_changes

    changes = list_changes("program", subject, since, until)
    subjects = sorted({ch["subject"] for ch in changes})
    result = {"changes": len(changes), "subjects": subjects,
              "change_ids": [ch["id"] for ch in changes],
              "evidence": [ch["evidence"] for ch in changes if ch["evidence"]]}
    return _wrap("program_activity", subject, since, until, result, *_def("program_activity"))


def _not_in_effect(subject, exercise, since, until, goal_id):
    d = _OBSERVATION_DEFS["goal_trajectory"]
    return _wrap("goal_trajectory", subject, since, until,
                 {"goal_id": goal_id, "exercise": exercise, "in_effect": False,
                  "target_e1rm": None, "deadline": None, "status": None,
                  "target_desc": None, "checkpoints_vs_actuals": [],
                  "completed": 0, "consecutive_misses": 0, "on_track": True,
                  "slippage": False,
                  "effective": {"as_of": until, "from_history": True}},
                 d["sources"],
                 "The requested goal was not in effect during the range.",
                 d["based_on"])


def _goal_trajectory(subject, since, until):
    from .goals import goal_progress
    from .history import state_at

    if not subject:
        raise RepsError("goal_trajectory needs a subject goal id or exercise")
    c = conn()
    gid = None
    try:
        gid = int(subject)
        row = c.execute("SELECT * FROM goals WHERE id = ?", (gid,)).fetchone()
    except ValueError:
        row = c.execute("SELECT * FROM goals WHERE exercise = ? ORDER BY id DESC LIMIT 1",
                        (subject.lower(),)).fetchone()
    if not row:
        raise RepsError(f"no goal '{subject}'")
    exercise = row["exercise"]
    st = state_at("goal", exercise, until)
    from_history = st["reconstructible"]
    if from_history:
        h = st["state"]
        eff_gid = h["goal_id"]
        if gid is not None and eff_gid != gid:
            return _not_in_effect(subject, exercise, since, until, gid)
        checkpoints = h["checkpoints"] or []
        target, deadline, status, desc = (h["target_e1rm"], h["deadline"],
                                          h["status"], h.get("target_desc"))
        grow = c.execute("SELECT created FROM goals WHERE id = ?", (eff_gid,)).fetchone()
        created = grow["created"] if grow else row["created"]
        in_effect = True
    elif st.get("reason", "").startswith("no recorded history for") \
            and row["created"][:10] <= until:
        eff_gid, checkpoints = row["id"], None
        target, deadline, status, desc = (row["target_e1rm"], row["deadline"],
                                          row["status"], row["target_desc"])
        created = row["created"]
        in_effect = True
    else:
        return _not_in_effect(subject, exercise, since, until,
                              row["id"] if gid is not None else None)
    goal = {"id": eff_gid, "exercise": exercise, "created": created,
            "target_e1rm": target, "deadline": deadline}
    prog = goal_progress(c, goal, checkpoints, through=until)
    pairs = [{"session_no": i + 1, "target": t,
              "actual": prog["actuals"][i]["e1rm"] if i < len(prog["actuals"]) else None,
              "actual_date": prog["actuals"][i]["date"] if i < len(prog["actuals"]) else None,
              "in_range": (prog["actuals"][i]["date"] if i < len(prog["actuals"]) else None) is not None
              and since <= prog["actuals"][i]["date"] <= until}
             for i, t in enumerate(prog["checkpoints"])]
    result = {"goal_id": eff_gid, "exercise": exercise, "in_effect": in_effect,
              "target_e1rm": target, "deadline": deadline,
              "status": status, "target_desc": desc, "checkpoints_vs_actuals": pairs,
              "completed": prog["completed"], "consecutive_misses": prog["consecutive_misses"],
              "on_track": prog["on_track"], "slippage": prog["slippage"],
              "effective": {"as_of": until, "from_history": from_history}}
    return _wrap("goal_trajectory", subject, since, until, result, *_def("goal_trajectory"))


def _adherence_summary(subject, since, until):
    from .adherence import (_classify_one, _recorded_days_by_date, _trained_by_date,
                            delays_rotation, drift_days, expected_day, get_anchor, match_day)
    from .history import list_changes, split_map_at, value_at
    from .program import get_rotation

    c = conn()
    rot_hist = list_changes("rotation", "rotation")
    anch_hist = list_changes("rotation", "anchor")
    prog_hist = list_changes("program")
    cur_rot = get_rotation(c)
    cur_anch = get_anchor(c)
    if not rot_hist and not cur_rot:
        raise RepsError("rotation adherence needs a rotation and an anchor")
    if not anch_hist and cur_anch is None:
        raise RepsError("rotation adherence needs a rotation and an anchor")
    # Prefetch once for the whole range: per-date completed training.
    # The rotation/anchor/split still fold per date (history can change them),
    # but those folds are in-Python over already-fetched change lists.
    # Rest-push shifts replay from the anchor active at the range start, so a
    # range opening mid-offset still classifies correctly; a re-pinned
    # rotation/anchor restarts the push count, as the live views do.
    span_anchor_date = value_at(anch_hist, since, "anchor_date")
    if span_anchor_date is None and not anch_hist and cur_anch is not None:
        span_anchor_date = cur_anch["date"]
    loop_start = min(since, span_anchor_date) if span_anchor_date else since
    trained_map = _trained_by_date(c, loop_start, until)
    recorded = _recorded_days_by_date(c, since, until)
    days = []
    shift = 0
    span = None
    day = date.fromisoformat(loop_start)
    end = date.fromisoformat(until)
    today = date.today()
    while day <= end:
        d = day.isoformat()
        rot = value_at(rot_hist, d, "rotation")
        if rot is None and not rot_hist:
            rot = [None if x == "rest" else x for x in cur_rot]
        anch = value_at(anch_hist, d, "anchor_date")
        anch_pos = value_at(anch_hist, d, "position")
        if anch is None and not anch_hist and cur_anch is not None:
            anch, anch_pos = cur_anch["date"], cur_anch["index"]
        rot_names = ([r if r is not None else "rest" for r in rot]
                     if isinstance(rot, list) and rot else None)
        anchor = ({"date": anch, "index": anch_pos}
                  if anch is not None and anch_pos is not None
                  and rot_names is not None and anch_pos < len(rot_names) else None)
        key = ((tuple(rot_names) if rot_names is not None else None),
               (anchor["date"], anchor["index"]) if anchor is not None else None)
        if key != span:
            span, shift = key, 0
        if rot_names is None or anchor is None:
            if d >= since:
                trained = trained_map.get(d, set())
                daymap = split_map_at(prog_hist, d, c)
                days.append({"date": d, "expected": None,
                             "trained": match_day(c, trained, daymap, recorded.get(d)),
                             "status": "unknown"})
        else:
            exp = expected_day(rot_names, anchor, d, shift)
            trained = trained_map.get(d, set())
            if day <= today and delays_rotation(d, anchor, exp, trained):
                shift += 1
            if d >= since:
                daymap = split_map_at(prog_hist, d, c)
                matched = match_day(c, trained, daymap, recorded.get(d))
                verdict = _classify_one(d, exp, trained, matched)
                if day > today:
                    verdict["status"] = "unknown"
                days.append(verdict)
        day += timedelta(days=1)
    counts: dict = {}
    for v in days:
        counts[v["status"]] = counts.get(v["status"], 0) + 1
    result = {"days": len(days), "by_status": counts,
              "trailing_off_days": drift_days(days),
              "coverage": {"rotation_history_since": rot_hist[0]["date"] if rot_hist else None,
                           "anchor_history_since": anch_hist[0]["date"] if anch_hist else None},
              "verdicts": [{"date": v["date"], "expected": v.get("expected"),
                            "trained": v.get("trained"), "status": v["status"]} for v in days]}
    return _wrap("adherence_summary", subject, since, until, result, *_def("adherence_summary"))


def _bodyweight_trend(subject, since, until):
    c = conn()
    rows = [{"date": r["date"], "kg": r["kg"]}
            for r in c.execute("SELECT date, kg FROM bodyweight "
                               "WHERE date BETWEEN ? AND ? ORDER BY date", (since, until)).fetchall()]
    if not rows:
        result = {"entries": [], "n": 0, "start_kg": None, "end_kg": None, "delta_kg": None}
    else:
        delta = round(rows[-1]["kg"] - rows[0]["kg"], 1)
        result = {"entries": rows, "n": len(rows), "start_kg": rows[0]["kg"],
                  "end_kg": rows[-1]["kg"], "delta_kg": delta}
    return _wrap("bodyweight_trend", subject, since, until, result, *_def("bodyweight_trend"))
