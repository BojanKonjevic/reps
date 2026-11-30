#!/usr/bin/env python3
"""MCP tools tested through the MCP interface (list + call on the server)."""

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

pytestmark = pytest.mark.skipif(
    os.environ.get("REPS_NO_MCP") == "1", reason="mcp dependency unavailable")


def call(name, args=None):
    from reps.mcp.server import call_tool
    return asyncio.run(call_tool(name, args or {}))


def test_tool_surface_is_domain_shaped(log_module):
    from reps.mcp.server import list_tool_names
    names = set(asyncio.run(list_tool_names()))
    for expected in ("session_start", "session_log_set", "session_end", "session_today",
                     "session_history", "plan", "progression_set", "goal_add",
                     "program_split_show", "program_rotation_status", "autoreg_apply",
                     "constants_show", "snapshot_export", "sync_push", "audit_data",
                     "muscle_map_set"):
        assert expected in names, f"missing tool {expected}"
    assert not any("cmd_" in n or n in ("main", "usage") for n in names), \
        "tools are domain operations, not CLI command wrappers"


def test_session_lifecycle_through_mcp(log_module):
    log = log_module
    started = call("session_start", {"note": "mcp test"})
    assert started["ok"] is True
    duration = {"workout_id": started["data"]["workout_id"], "duration_min": 73}
    assert call("session_set_duration", duration)["ok"] is False
    logged = call("session_log_set", {"exercise": "bench", "weight": 80, "reps": 5,
                                      "muscles": "chest"})
    assert logged["ok"] is True
    assert logged["data"]["set_id"] >= 1
    today = call("session_today", {})
    assert today["ok"] is True and today["data"]["open"] is True
    hist = call("session_history", {"exercise": "bench"})
    assert hist["ok"] is True and hist["data"][0]["exercise"] == "bench"
    assert call("progression_set", {"exercise": "bench", "verdict": "baseline",
                                   "next_weight": 82.5, "next_reps": 5, "direction": "flat"})["ok"] is True
    log.set_split("Upper A", 1, "bench", 5)
    assert call("program_split_reconcile", {"day": "Upper A"})["ok"] is True
    ended = call("session_end", {"note": "mcp done"})
    assert ended["ok"] is True
    assert call("session_set_duration", {**duration, "duration_min": 0})["ok"] is False
    corrected = call("session_set_duration", duration)
    assert corrected["ok"] is True
    assert corrected["data"]["reported_duration_min"] == 73


def test_refusals_surface_as_errors(log_module):
    log = log_module
    bad = call("session_log_set", {"exercise": "bench", "weight": 80, "reps": 5})
    assert bad["ok"] is False, "log with no open workout must refuse, not invent one"
    assert "no open workout" in bad["error"]
    assert call("session_delete_set", {"set_id": 999999})["ok"] is False
    missing = call("progression_set", {"exercise": "bench", "verdict": "hit",
                                       "next_weight": 82.5, "next_reps": 5, "direction": "up"})
    assert missing["ok"] is False
    assert "no open workout" in missing["error"]


def test_explicit_split_day_through_mcp(log_module):
    log_module.set_exercise_mapping("bench", "chest")
    log_module.set_split("Upper A", 1, "bench", 3)
    log_module.set_split("Upper B", 1, "bench", 3)
    assert not call("session_start", {"split_day": "unknown"})["ok"]
    started = call("session_start", {"split_day": "Upper A"})
    assert started["ok"]
    assert call("session_today")["data"]["workout"]["split_day"] == "Upper A"
    assert not call("session_start", {"split_day": "Upper B"})["ok"]
    corrected = call("session_update_workout", {
        "workout_id": started["data"]["workout_id"],
        "field": "split_day",
        "value": "Upper B",
    })
    assert corrected["ok"]
    assert call("session_today")["data"]["workout"]["split_day"] == "Upper B"


def test_closed_vocabularies_reject_at_the_schema(log_module):
    """Finite domain vocabularies are enforced by tool schemas, before domain logic runs."""
    import pytest
    with pytest.raises(Exception, match="verdict"):
        call("progression_set", {"exercise": "bench", "verdict": "smashed",
                                 "next_weight": 82.5, "next_reps": 5, "direction": "up"})
    with pytest.raises(Exception, match="direction"):
        call("progression_set", {"exercise": "bench", "verdict": "hit",
                                 "next_weight": 82.5, "next_reps": 5, "direction": "sideways"})
    with pytest.raises(Exception, match="tier"):
        call("program_priority_set", {"muscle": "chest", "tier": "urgent"})
    with pytest.raises(Exception, match="scope"):
        call("program_deload_set", {"scope": "planet", "subject": "bench"})


def test_read_tools_share_domain_logic(log_module):
    log = log_module
    log.start_workout("read check")
    log.log_set("bench", 80, 5, "", "chest", False)
    assert call("session_exercises", {})["data"] == ["bench"]
    assert call("muscle_map_show", {"exercise": "bench"})["ok"] is True
    assert call("program_split_show", {})["ok"] is True
    plan = call("plan", {})
    assert plan["ok"] is True and "lifts" in json.dumps(plan["data"])
    assert call("session_stats", {})["ok"] is True
    assert call("session_calendar", {})["ok"] is True


def test_plan_shows_same_day_target_and_stronger_late_set(log_module):
    for exercise, muscle in (("incline", "chest"), ("pec deck", "chest"), ("row", "back")):
        log_module.set_exercise_mapping(exercise, muscle)
    for day, order in (("U1", ("pec deck", "incline")), ("U3", ("incline", "row"))):
        for slot, exercise in enumerate(order, 1):
            log_module.set_split(day, slot, exercise, 1)

    for work in ((('incline', 80, 8), ('row', 60, 8)), (('pec deck', 50, 10), ('incline', 80, 9))):
        assert call("session_start")["ok"]
        for exercise, weight, reps in work:
            assert call("session_log_set", {"exercise": exercise, "weight": weight, "reps": reps})["ok"]
            assert call("progression_set", {"exercise": exercise, "verdict": "hit", "next_weight": weight,
                                            "next_reps": reps + 1, "direction": "up"})["ok"]
        assert call("session_end")["ok"]

    u3 = call("plan", {"slot": "U3"})["data"]
    u1 = call("plan", {"slot": "U1"})["data"]
    assert u3["progression"]["incline"]["next"] == "80x9"
    assert u1["progression"]["incline"]["next"] == "80x10"
    incline = u3["split"]["slots"][0]["context"]["incline"]
    assert incline["last_comparable"]["top_set"]["reps"] == 8
    assert incline["minimum_target"] == {"weight": 80, "reps": 9, "e1rm": 104.0, "is_pr": False}
    assert incline["best_recent"]["top_set"]["reps"] == 9
    assert incline["best_recent"]["day"] == "U1"
    assert incline["best_recent"]["preceding_work"] == [{"moves": ["pec deck"], "sets": 1}]
    prs = call("session_prs", {"workout_id": incline["best_recent"]["workout_id"]})["data"]["prs"]
    assert any(p["exercise"] == "incline" and p["is_pr"] for p in prs)

    assert call("session_start")["ok"]
    assert call("session_log_set", {"exercise": "pec deck", "weight": 50, "reps": 10})["ok"]
    live = call("plan", {"slot": "U3"})["data"]["split"]["slots"][0]
    assert live["progression"]["incline"] is None
    assert live["context"]["incline"]["comparison_before"] == [{"moves": ["pec deck"], "sets": 1}]


def test_progression_minimum_checks_range_and_exact_record(log_module):
    log_module.start_workout("record check")
    log_module.log_set("hack squat", 97, 8, "", "quads")
    anchor = {"exercise": "hack squat", "weight": 97, "reps": 8, "require_pr": True}
    result = call("progression_minimum", anchor)
    assert result["ok"] and result["data"]["target"] == {
        "weight": 97, "reps": 9, "e1rm": 126.1, "is_pr": True}
    assert call("progression_minimum", {**anchor, "max_reps": 8})["data"]["target"] is None
    assert not call("progression_minimum", {**anchor, "reps": 25})["ok"]
    assert not call("progression_minimum", {**anchor, "next_weight": 97})["ok"]


def test_program_tools_through_mcp(log_module):
    log = log_module
    assert call("program_priority_set", {"muscle": "chest", "tier": "priority"})["ok"] is True
    assert call("program_priority_list", {})["ok"] is True
    assert call("program_priority_clear", {"muscle": "chest"})["ok"] is True
    assert call("program_rule_add", {"text": "mcp rule", "subject": "test"})["ok"] is True
    rules = call("program_rule_list", {})
    assert rules["ok"] is True
    rid = rules["data"]["rules"][-1]["id"] if isinstance(rules["data"], dict) else rules["data"][-1]["id"]
    assert call("program_rule_confirm", {"rule_id": rid, "archive": True})["ok"] is True
    assert call("program_flag_add", {"subject": "bench", "reason": "mcp"})["ok"] is True
    assert call("program_flag_list", {})["ok"] is True
    log.set_exercise_mapping("bench", "chest")
    log.set_split("Upper A", 1, "bench", 3)
    assert call("program_rotation_set", {"days": ["Upper A", "rest"]})["ok"] is True
    assert call("program_rotation_show", {})["ok"] is True
    assert call("program_compaction_set", {"postponed_until": "2026-12-01"})["ok"] is True
    assert call("program_compaction_show", {})["ok"] is True
    assert call("program_rotation_anchor", {"date": "2026-09-01", "day": "Upper A"})["ok"] is True
    assert call("program_rotation_status", {})["ok"] is True


def test_weigh_backfill_and_delete_through_mcp(log_module):
    """A dated weigh-in can be logged on a past date and removed again."""
    assert call("session_weigh", {"kg": 83, "day": "2020-01-01"})["ok"] is True
    assert call("session_weigh", {"kg": 83, "day": "2999-01-01"})["ok"] is False
    assert call("session_unweigh", {"day": "2020-01-01"})["ok"] is True
    assert call("session_unweigh", {"day": "2020-01-01"})["ok"] is False


def test_rest_push_visible_through_mcp(log_module):
    """Resting on a training day pushes the schedule, visible via status tools."""
    from datetime import date, timedelta
    log = log_module
    log.set_exercise_mapping("bench", "chest")
    log.set_split("Upper A", 1, "bench", 3)
    log.set_split("Lower A", 1, "bench", 3)
    assert call("program_rotation_set", {"days": ["Upper A", "Lower A", "rest"]})["ok"] is True
    today = date.today()
    assert call("program_rotation_anchor",
                {"date": (today - timedelta(days=3)).isoformat(), "day": "Upper A"})["ok"] is True
    assert call("session_rest", {"day": today.isoformat(), "note": "sick"})["ok"] is True
    status = call("program_rotation_status",
                  {"from_date": (today - timedelta(days=3)).isoformat(),
                   "to_date": today.isoformat()})
    assert status["ok"] is True
    by_date = {e["date"]: e for e in status["data"]}
    assert by_date[today.isoformat()]["status"] == "rest_ok"
    assert by_date[today.isoformat()]["expected"] == "Upper A"
    obs = call("observe", {"metric": "adherence_summary", "subject": "",
                           "since": today.isoformat(),
                           "until": (today + timedelta(days=1)).isoformat()})
    assert obs["ok"] is True
    verdicts = {v["date"]: v for v in obs["data"]["result"]["verdicts"]}
    tomorrow = verdicts[(today + timedelta(days=1)).isoformat()]
    assert tomorrow["expected"] == "Upper A"
    assert tomorrow["status"] == "unknown"


def test_history_and_observe_through_mcp(log_module):
    log = log_module
    log.start_workout("history mcp")
    log.log_set("bench", 80, 5, "", "chest", False)
    assert call("program_split_set", {"day": "Upper A", "slot": 1, "movements": "bench",
                                      "sets": 3, "evidence": "mcp"})["ok"] is True
    listed = call("history_list", {"domain": "program", "subject": "active:Upper A"})
    assert listed["ok"] is True and len(listed["data"]) == 1
    cid = listed["data"][0]["id"]
    assert listed["data"][0]["evidence"] == "mcp"
    assert call("history_get", {"change_id": cid})["ok"] is True
    state = call("history_state", {"domain": "program", "subject": "active:Upper A"})
    assert state["ok"] is True and state["data"]["reconstructible"] is True
    assert call("history_revert", {"change_id": cid, "evidence": "mcp undo"})["ok"] is True
    assert call("history_revert", {"change_id": cid})["ok"] is False
    obs = call("observe", {"metric": "muscle_volume", "subject": "chest"})
    assert obs["ok"] is True and "provenance" in obs["data"]
    assert call("observe", {"metric": "lift_trend"})["ok"] is False


def test_history_vocabularies_reject_at_the_schema(log_module):
    import pytest
    with pytest.raises(Exception, match="domain"):
        call("history_list", {"domain": "autoreg"})
    with pytest.raises(Exception, match="metric"):
        call("observe", {"metric": "vibes"})


def test_constants_and_snapshot_through_mcp(log_module):
    assert call("constants_validate", {})["ok"] is True
    chest = call("constants_show", {"key": "muscles.chest"})
    assert chest["ok"] is True and chest["data"]["mev"] == 8
    snap = call("snapshot_export", {})
    assert snap["ok"] is True and "sessions" in snap["data"]
    from reps.models import SnapshotModel
    SnapshotModel.model_validate(snap["data"])


def test_destructive_paths_through_mcp(log_module):
    """Every destructive tool is reachable via call_tool and refuses cleanly."""
    log = log_module
    log.start_workout("destructive mcp")
    logged = call("session_log_set", {"exercise": "bench", "weight": 80, "reps": 5,
                                      "muscles": "chest"})
    assert logged["ok"] is True
    sid = logged["data"]["set_id"]
    # Update + delete set round-trip through MCP.
    assert call("session_update_set", {"set_id": sid, "field": "note",
                                       "value": "mcp note"})["ok"] is True
    assert call("session_update_set", {"set_id": sid, "field": "weight",
                                       "value": "nan"})["ok"] is False
    assert call("session_delete_set", {"set_id": sid})["ok"] is True
    assert call("session_delete_set", {"set_id": sid})["ok"] is False
    assert call("session_update_set", {"set_id": 999999, "field": "note",
                                       "value": "x"})["ok"] is False
    # Rest/weigh/get/range/notes/prs/context read paths through MCP.
    assert call("session_weigh", {"kg": 80})["ok"] is True
    assert call("session_get", {"day": "2026-09-27"})["ok"] is True
    assert call("session_range", {"from_date": "2026-09-01",
                                  "to_date": "2026-09-27"})["ok"] is True
    assert call("session_notes", {})["ok"] is True
    assert call("session_context", {})["ok"] is True
    assert call("muscle_map_note", {"exercise": "bench",
                                    "text": "mcp note"})["ok"] is True
    assert call("muscle_rename", {"old": "bench", "new": "bench"})["ok"] is False
    log.set_exercise_mapping("press", "chest,triceps")
    assert call("muscle_merge", {"old": "press", "new": "bench"})["ok"] is False
    assert call("program_split_move", {"day": "Upper A", "exercise": "bench",
                                       "to_slot": 1})["ok"] is False
    assert call("program_split_diff", {})["ok"] is True
    assert call("program_split_revert", {"day": "Nope"})["ok"] is False
    assert call("program_deload_clear", {})["ok"] is True
    assert call("program_flag_consume", {"flag_id": 999999})["ok"] is False
    assert call("progression_show", {})["ok"] is True
    assert call("goal_show", {})["ok"] is True
    assert call("goal_show", {"goal_id": 999999})["ok"] is False
    log.set_exercise_mapping("squat", "quads,glutes")
    log.set_split("Lower A", 1, "squat", 3)
    g = call("goal_add", {"exercise": "squat", "target_e1rm": 150,
                          "deadline": "2027-06-01", "desc": "mcp",
                          "start_e1rm": 100.0})
    assert g["ok"] is True
    gid = g["data"]["goal_id"]
    assert call("goal_show", {"goal_id": gid})["ok"] is True
    assert call("goal_rewrite", {"goal_id": gid})["ok"] is True
    assert call("goal_drop", {"goal_id": gid})["ok"] is True
    assert call("goal_drop", {"goal_id": gid})["ok"] is False
    assert call("autoreg_log", {})["ok"] is True
    assert call("autoreg_revert", {"change_id": 999999})["ok"] is False
    assert call("doctor", {})["ok"] is True
    assert call("constants_set", {"key": "thresholds.trend_top_lifts",
                                  "value": "8"})["ok"] is True
    assert call("constants_set", {"key": "thresholds.trend_top_lifts",
                                  "value": '"eight"'})["ok"] is False
    assert call("maintenance_dump", {})["ok"] is True
    assert call("maintenance_restore", {})["ok"] is False  # open workout refuses


def test_mcp_result_contract_has_no_output_branch(log_module):
    """Handlers return data/error only; the output shape is legacy transport text."""
    log = log_module
    log.start_workout("contract")
    ok = call("session_today", {})
    assert ok["ok"] is True and "data" in ok and "output" not in ok
    bad = call("session_log_set", {"exercise": "bench", "weight": 80, "reps": 5})
    # No open-workout mapping yet in this path? bench is unmapped without muscles.
    assert bad["ok"] is False and "error" in bad
