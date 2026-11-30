"""reps.mcp: canonical machine interface for agents.

MCP is the sole normal way to operate Reps. These tools are thin adapters:
each handler translates structured MCP inputs into one existing Reps
domain operation and returns its result. No business logic lives here;
invariants are enforced once, in the domain modules. Domain refusals
(RepsError) become error results; anything else propagates as a tool error.

Result contract: every tool returns a dict with "ok" true/false.
- ok true with structured output: {"ok": true, "data": <payload>}
- failure (domain refused): {"ok": false, "error": <reason>}

The test-only call_tool helper historically also produced {"ok": true,
"output": ...} for unparseable transport text; that shape is retired and
documented here so clients never branch on it.
"""

import json
from collections.abc import Callable
from typing import Any, Literal, Optional

from mcp.server import MCPServer

from reps import adherence as _adherence
from reps import audit as _audit
from reps import autoreg as _autoreg
from reps import blocks as _blocks
from reps import constants as _constants
from reps import goals as _goals
from reps import history as _history
from reps import muscles as _muscles
from reps import observations as _observations
from reps import plan as _plan
from reps import program as _program
from reps import progression as _progression
from reps import sessions as _sessions
from reps import sync as _sync
from reps.errors import RepsError

mcp = MCPServer("reps")

# Closed vocabularies come from reps/vocab.py (the single owner), so tool
# inputSchema enumerates the legal values without a second definition.
# SetField/WorkoutField stay local: they describe MCP call shapes, not domain facts.
from reps.vocab import (DeloadScope as Scope,
                         Direction, HistoryDomain as HistoryDomain,
                         ObserveMetric as ObserveMetric,
                         PriorityTier as Tier, SplitVariant as Variant,
                         Verdict)
SetField = Literal["weight", "reps", "exercise", "note"]
WorkoutField = Literal["notes", "date", "status", "split_day"]


def call_domain(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Call one domain operation and shape its return into the result contract.

    This translates values and domain exceptions only; it never parses
    output text, because domain functions return data directly. Connections
    opened by the domain call are closed here: MCP is the sole normal agent
    interface, so one backstop per tool call covers all agent traffic
    (direct Python callers own their own connections via closing_conn()).
    """
    try:
        result = fn(*args, **kwargs)
    except RepsError as e:
        return {"ok": False, "error": str(e)}
    finally:
        try:
            from reps.db import close_all as _close_all
            _close_all()
        except Exception:
            pass
    return {"ok": True, "data": result}


async def list_tool_names() -> list[str]:
    """Tool names through the MCP interface (what an agent discovers)."""
    return [t.name for t in await mcp.list_tools()]


async def call_tool(name: str, arguments: dict) -> dict:
    """Invoke one tool through the MCP interface and return its structured result.

    Contract shapes only: {"ok": True, "data"} on success, {"ok": False,
    "error"} on refusal. The legacy {"ok": True, "output"} branch is kept
    only for unparseable transport text in tests, never produced by handlers.
    """
    result = await mcp.call_tool(name, arguments)
    texts = [b.text for b in getattr(result, "content", []) if hasattr(b, "text")]
    if getattr(result, "isError", False):
        return {"ok": False, "error": "".join(texts)}
    structs = getattr(result, "structured_content", None)
    if isinstance(structs, dict) and structs:
        return structs
    if texts:
        try:
            return json.loads("".join(texts))
        except ValueError:
            return {"ok": True, "output": "".join(texts)}
    return {"ok": True, "data": None}


@mcp.tool()
def block_list() -> dict:
    """List current and finished training blocks with notes and confirmed program changes."""
    return call_domain(_blocks.list_blocks)


@mcp.tool()
def block_preview_start(start_date: str) -> dict:
    """Preview net program changes since the previous block. Confirm the items with the user."""
    return call_domain(_blocks.preview_start, start_date)


@mcp.tool()
def block_start(start_date: str, confirmed_change_ids: list[int]) -> dict:
    """Start a block on the given date. Supply the confirmed IDs from block_preview_start."""
    return call_domain(_blocks.start_block, start_date, confirmed_change_ids)


@mcp.tool()
def block_close(end_date: str, coach_note: str) -> dict:
    """Close the active block on the inclusive end date and save its final coach note."""
    return call_domain(_blocks.close_block, end_date, coach_note)


@mcp.tool()
def block_correct(block_id: int, start_date: str | None = None,
                  end_date: str | None = None, coach_note: str | None = None) -> dict:
    """Correct a block's dates or final note without leaving workouts outside a block."""
    return call_domain(_blocks.correct_block, block_id, start_date, end_date, coach_note)


# === sessions ===


@mcp.tool()
def session_start(note: str = "", day: str | None = None, split_day: str | None = None) -> dict:
    """Open a new workout. Workouts are only created explicitly, never auto-created.

    Args:
        note: Optional opening note for the session.
        day: Workout date, defaults to today. It must fall inside a training block.
        split_day: Actual split day the user is training, for example L1.
    """
    return call_domain(_sessions.start_workout, note, day, split_day)


@mcp.tool()
def session_log_set(exercise: str, weight: float, reps: int, note: str = "",
                    muscles: str = "", bodyweight: bool = False) -> dict:
    """Log one set into the open workout. Fails when no workout is open.

    Args:
        exercise: Canonical lift name (lowercase training name).
        weight: Load in kg (extra only for weighted bodyweight work, 0 with bodyweight flag for true bodyweight).
        reps: Performed reps, positive integer.
        note: Free feel/form note. Failure is the silent default, never logged.
        muscles: Comma list for first use of a movement, recorded forever.
        bodyweight: True only for true bodyweight-only moves logged at 0.
    """
    return call_domain(_sessions.log_set, exercise, weight, reps, note, muscles, bodyweight)


@mcp.tool()
def session_update_set(set_id: int, field: SetField, value: str) -> dict:
    """Correct one set by id.

    Args:
        set_id: Exact set id (confirm in chat before destructive calls).
        field: One of weight, reps, exercise, note.
        value: New value.
    """
    return call_domain(_sessions.update_set, set_id, field, value)


@mcp.tool()
def session_update_workout(workout_id: int, field: WorkoutField, value: str) -> dict:
    """Correct one workout by id.

    Args:
        workout_id: Exact workout id.
        field: One of notes, date, status, split_day.
        value: New value.
    """
    return call_domain(_sessions.update_workout, workout_id, field, value)


@mcp.tool()
def session_set_duration(workout_id: int, duration_min: int | None) -> dict:
    """Record the actual duration of a completed workout logged after training.
    Ask the user for the duration if they have not supplied it. Live logging
    uses set timestamps by default.

    Args:
        workout_id: Exact completed workout id.
        duration_min: Positive whole minutes, or null to use timestamps again.
    """
    return call_domain(_sessions.set_workout_duration, workout_id, duration_min)


@mcp.tool()
def session_delete_set(set_id: int) -> dict:
    """Delete one set by id. Confirm the exact id in chat first.
    Logged to the audit log with timestamp and args.

    Args:
        set_id: Exact set id.
    """
    from reps.auditlog import log_destructive
    log_destructive("session_delete_set", {"set_id": set_id})
    return call_domain(_sessions.delete_set, set_id)


@mcp.tool()
def session_delete_workout(workout_id: int) -> dict:
    """Delete one workout by id. Confirm the exact id in chat first.
    Logged to the audit log with timestamp and args.

    Args:
        workout_id: Exact workout id.
    """
    from reps.auditlog import log_destructive
    log_destructive("session_delete_workout", {"workout_id": workout_id})
    return call_domain(_sessions.delete_workout, workout_id)


@mcp.tool()
def session_end(note: str = "", force: str = "") -> dict:
    """Close the open workout after the end gate passes (progression for every
    trained lift, new exercises reconciled, deload note when training deloaded).

    Args:
        note: Short session summary (feel, sleep, pain, what moved well).
        force: Reason to skip writeback items, recorded in the workout note. Never skips missing muscles.
    """
    if force:
        from reps.auditlog import log_destructive
        log_destructive("session_end", {"force": force})
    return call_domain(_sessions.end_workout, note, force or None)


@mcp.tool()
def session_check(note: str = "") -> dict:
    """Preview the end gate without closing: what is still outstanding.

    Args:
        note: Draft end note to check against the gate.
    """
    return call_domain(_sessions.check_end_gate, note)


@mcp.tool()
def session_rest(day: str, note: str = "") -> dict:
    """Attach an optional note to a rest day. Days without training are already rest.

    Args:
        day: Date yyyy-mm-dd. Backfill allowed, future refused.
        note: Optional rest note.
    """
    return call_domain(_sessions.mark_rest, day, note)


@mcp.tool()
def session_weigh(kg: float, note: str = "", day: str = "") -> dict:
    """Log a bodyweight entry (gym scale, one per day is enough).

    Args:
        kg: Bodyweight in kg.
        note: Optional note.
        day: Date yyyy-mm-dd, defaults to today. Backfill allowed, future refused.
    """
    return call_domain(_sessions.record_bodyweight, kg, note, day or None)


@mcp.tool()
def session_unweigh(day: str) -> dict:
    """Remove the bodyweight entry for one date.

    Args:
        day: Date yyyy-mm-dd.
    """
    return call_domain(_sessions.delete_bodyweight, day)


@mcp.tool()
def session_today() -> dict:
    """Ground truth for the open workout and today's sets."""
    return call_domain(_sessions.get_today)


@mcp.tool()
def session_exercises() -> dict:
    """Every known exercise name for canonical-name checks before logging."""
    return call_domain(_sessions.list_exercises)


@mcp.tool()
def session_history(exercise: str, limit: int = 50) -> dict:
    """Recent sets for one exercise, newest first.

    Args:
        exercise: Canonical lift name.
        limit: Max rows.
    """
    return call_domain(_sessions.get_history, exercise, limit)


@mcp.tool()
def session_get(day: str) -> dict:
    """Full detail for one dated session.

    Args:
        day: Date yyyy-mm-dd.
    """
    return call_domain(_sessions.get_session, day)


@mcp.tool()
def session_range(from_date: str, to_date: str) -> dict:
    """Review-mode bulk pull over a date range. Feeds agent reasoning, never shown raw.

    Args:
        from_date: Start yyyy-mm-dd.
        to_date: End yyyy-mm-dd.
    """
    return call_domain(_sessions.get_session_range, from_date, to_date)


@mcp.tool()
def session_notes(limit: int = 200) -> dict:
    """Recent set/session notes for pain and feel context.

    Args:
        limit: Max rows.
    """
    return call_domain(_sessions.get_notes, limit)


@mcp.tool()
def session_calendar() -> dict:
    """Workout calendar from the first recorded day through today, including rest days."""
    return call_domain(_sessions.get_calendar)


@mcp.tool()
def session_stats() -> dict:
    """Aggregate training numbers."""
    return call_domain(_sessions.get_stats)


@mcp.tool()
def session_prs(workout_id: int) -> dict:
    """Computed PR flags per set in a workout (first set per lift is baseline, never a PR).

    Args:
        workout_id: Workout to report on.
    """
    return call_domain(_sessions.session_prs, workout_id)


@mcp.tool()
def session_context(limit: int = 3) -> dict:
    """Canonical lift names plus recent context for disambiguation.

    Args:
        limit: Sessions of context.
    """
    return call_domain(_sessions.get_context, limit)


# === muscles ===


@mcp.tool()
def muscle_map_show(exercise: str = "") -> dict:
    """Recorded muscle mapping (authoritative per lift) and setup notes.

    Args:
        exercise: Lift name, or empty for the full map.
    """
    return call_domain(_muscles.get_mapping, exercise or None)


@mcp.tool()
def muscle_map_set(exercise: str, muscles: str, bodyweight: bool = False) -> dict:
    """Record the muscle answer for a movement forever.

    Args:
        exercise: Lift name.
        muscles: Comma list of tracked groups.
        bodyweight: True for bodyweight-only moves.
    """
    return call_domain(_muscles.set_exercise_mapping, exercise, muscles, bodyweight)


@mcp.tool()
def muscle_map_note(exercise: str, text: str) -> dict:
    """Write a permanent per-movement setup fact (setup values live here, never in set notes).

    Args:
        exercise: Lift name.
        text: Setup fact.
    """
    return call_domain(_muscles.set_movement_note, exercise, text)


@mcp.tool()
def muscle_rename(old: str, new: str) -> dict:
    """Merge duplicate lift names, keeping history.

    Args:
        old: Existing name to merge away.
        new: Canonical surviving name.
    """
    return call_domain(_muscles.rename_exercise, old, new)


@mcp.tool()
def muscle_merge(old: str, new: str) -> dict:
    """Merge one lift into an existing lift, refusing on conflicting muscle sets.

    Args:
        old: Lift name to merge away.
        new: Existing lift surviving the merge.
    """
    return call_domain(_muscles.merge_exercises, old, new)


# === plan ===


@mcp.tool()
def plan(slot: str = "", verbose: bool = False) -> dict:
    """Computed session state bundle: today, slot guess, volume, ledger, lifts,
    split, goals, rules, progression, flags, priority, deload, autoreg. Read
    this first at session start, before MEMORY.md judgment state.

    Each split movement carries its comparable target, earlier planned or
    logged work, last comparable result, and best recent result across days.
    Its minimum_target gives the next same-load rep from the last comparable set.
    Autoregulation signals include the day whose comparable exposures triggered them.

    Args:
        slot: Override the slot guess with an explicit day.
        verbose: Include human-readable highlights alongside the bundle.
    """
    return call_domain(_plan.get_plan, slot or None, verbose)


# === program ===


@mcp.tool()
def program_split_show(day: str = "", variant: Variant = "active") -> dict:
    """Read the program. Active is the exact program planned from; baseline is reference only.

    Args:
        day: Optional single day.
        variant: active or baseline.
    """
    return call_domain(_program.get_split, day or None, variant)


@mcp.tool()
def program_split_set(day: str, slot: int, movements: str, sets: int,
                      variant: Variant = "active", evidence: str = "") -> dict:
    """Routine active-split update (one-off swaps add the alternate here, never a rewrite).

    Args:
        day: Split day name.
        slot: Slot number.
        movements: Movement expression.
        sets: Working set count.
        variant: active normally, baseline only for explicit major program changes.
        evidence: Why this edit happened (stored with the state change).
    """
    return call_domain(_program.set_split, day, slot, movements, sets, variant, evidence)


@mcp.tool()
def program_split_move(day: str, exercise: str, to_slot: int, evidence: str = "") -> dict:
    """Move an exercise between slots on a day.

    Args:
        day: Split day name.
        exercise: Exercise to move.
        to_slot: Destination slot number.
        evidence: Why this move happened (stored with the state change).
    """
    return call_domain(_program.move_split, day, exercise, to_slot, evidence)


@mcp.tool()
def program_split_reconcile(day: str, after: str = "", evidence: str = "") -> dict:
    """Append newly logged exercises to a day (the end gate enforces this).

    Args:
        day: Split day name.
        after: Optional exercise to insert after.
        evidence: Why these exercises were added (stored with the state change).
    """
    return call_domain(_program.reconcile_split, day, after or None, evidence)


@mcp.tool()
def program_split_diff() -> dict:
    """Active versus baseline divergence."""
    return call_domain(_program.diff_split)


@mcp.tool()
def program_split_revert(day: str = "", evidence: str = "") -> dict:
    """Revert active toward baseline, whole program or one day.

    Args:
        day: Optional single day, or empty for the whole program.
        evidence: Why the revert happened (stored with the state change).
    """
    return call_domain(_program.revert_split, day or None, evidence)


@mcp.tool()
def program_priority_set(muscle: str, tier: Tier, until: str = "", evidence: str = "") -> dict:
    """Bring a muscle up or down: tier breaks ties for slack volume.

    Args:
        muscle: Tracked muscle.
        tier: One of priority, maintain, deprioritize.
        until: Optional expiry date.
        evidence: Why this tier was set (stored with the state change).
    """
    return call_domain(_program.set_priority, muscle, tier, until or None, evidence)


@mcp.tool()
def program_priority_clear(muscle: str, evidence: str = "") -> dict:
    """Clear a muscle priority tier.

    Args:
        muscle: Tracked muscle.
        evidence: Why the tier was cleared (stored with the state change).
    """
    return call_domain(_program.clear_priority, muscle, evidence)


@mcp.tool()
def program_priority_list() -> dict:
    """Current muscle priority tiers."""
    return call_domain(_program.list_priorities)


@mcp.tool()
def program_deload_set(scope: Scope, subject: str, evidence: str = "") -> dict:
    """Mark a lift or slot as deloaded (volume down per SCIENCE.md, trajectory resumes next session).

    Args:
        scope: One of lift, slot.
        subject: Lift or slot name.
        evidence: What triggered the deload (stored with the state change).
    """
    return call_domain(_program.set_deload, scope, subject, evidence)


@mcp.tool()
def program_deload_clear(evidence: str = "") -> dict:
    """Clear deload state after the deload session ends (appends the dated state line).

    Args:
        evidence: Session outcome note (stored with the state change).
    """
    return call_domain(_program.clear_deload, evidence)


@mcp.tool()
def program_rule_add(text: str, subject: str = "", expires: str = "", evidence: str = "") -> dict:
    """Write a durable pref or plan down as a rule.

    Args:
        text: Rule text.
        subject: Optional subject the rule governs.
        expires: Optional expiry date.
        evidence: Why this rule was written (stored with the state change).
    """
    return call_domain(_program.add_rule, text, subject or None, expires or None, evidence)


@mcp.tool()
def program_rule_list(expiring_within: Optional[int] = None) -> dict:
    """Rules with confirmation state (expired or expiring soon need one answer, then reactivate or archive).

    Args:
        expiring_within: Optional day window for the needs-confirm slice.
    """
    return call_domain(_program.list_rules, expiring_within)


@mcp.tool()
def program_rule_confirm(rule_id: int, extend: str = "", archive: bool = False,
                         evidence: str = "") -> dict:
    """Reactivate (extend) or archive a rule. Nothing durable is deleted without an answer.

    Args:
        rule_id: Exact rule id.
        extend: New expiry date for reactivation.
        archive: Archive instead of extending.
        evidence: Why this decision was made (stored with the state change).
    """
    return call_domain(_program.confirm_rule, rule_id, extend or None, archive, evidence)


@mcp.tool()
def program_flag_add(subject: str, reason: str) -> dict:
    """Flag clear over/underperformance versus ledger headroom.

    Args:
        subject: Exercise or muscle.
        reason: Why it is flagged.
    """
    return call_domain(_program.add_flag, subject, reason)


@mcp.tool()
def program_flag_list() -> dict:
    """Open flags."""
    return call_domain(_program.list_flags)


@mcp.tool()
def program_flag_consume(flag_id: int) -> dict:
    """Consume a flag that outlived its session.

    Args:
        flag_id: Exact flag id.
    """
    return call_domain(_program.consume_flag, flag_id)


@mcp.tool()
def program_rotation_show() -> dict:
    """Rotation order (day names, "rest" for rest entries)."""
    return call_domain(_program.show_rotation)


@mcp.tool()
def program_rotation_set(days: list[str], evidence: str = "") -> dict:
    """Replace the rotation order. Days must exist as split days; "rest" for rest entries.

    Args:
        days: Ordered day names ("rest" allowed).
        evidence: Why the rotation changed (stored with the state change).
    """
    return call_domain(_program.set_rotation, days, evidence)


@mcp.tool()
def program_compaction_show() -> dict:
    """Compaction markers (last compacted, postponed until)."""
    return call_domain(_program.get_compaction)


@mcp.tool()
def program_compaction_set(last_compacted: str = "", postponed_until: str = "") -> dict:
    """Write compaction markers with typed args.

    Args:
        last_compacted: "never" or "Mon D YYYY", empty leaves unchanged.
        postponed_until: YYYY-MM-DD, empty leaves unchanged.
    """
    return call_domain(_program.set_compaction,
                       last_compacted or None, postponed_until or None)


@mcp.tool()
def program_rotation_anchor(date: str, day: str, evidence: str = "") -> dict:
    """Anchor the rotation schedule to a date. Drift asks for a re-anchor, never re-anchors silently.

    Args:
        date: Anchor date yyyy-mm-dd.
        day: Rotation day trained that date.
        evidence: Why the schedule was re-anchored (stored with the state change).
    """
    return call_domain(_adherence.anchor_rotation, date, day, evidence)


@mcp.tool()
def program_rotation_status(from_date: str = "", to_date: str = "") -> dict:
    """Per-date rotation verdicts over a range. Adherence counts come from here, never a hand tally.

    Args:
        from_date: Start yyyy-mm-dd, defaults to the volume window.
        to_date: End yyyy-mm-dd, defaults to today.
    """
    return call_domain(_adherence.get_rotation_status, from_date or None, to_date or None)


# === progression and goals ===


@mcp.tool()
def progression_minimum(exercise: str, weight: float, reps: int, next_weight: Optional[float] = None,
                        min_reps: Optional[int] = None, max_reps: Optional[int] = None,
                        require_pr: bool = False) -> dict:
    """Calculate the smallest progression from a chosen set. Read only.

    Args:
        exercise: Canonical lift name, used to check the actual all-time record.
        weight: Load of the chosen anchor set.
        reps: Reps of the chosen anchor set.
        next_weight: Smallest verified available load increase. Omit for one more rep at the same load.
        min_reps: Lower bound of the planned rep range, defaults to the program minimum.
        max_reps: Upper bound of the planned rep range, defaults to the e1RM rep cap.
        require_pr: Require the target to beat the all-time best as well as the chosen anchor.

    The target is null if a single step cannot meet the request within the rep range.
    """
    return call_domain(_progression.suggest_minimum, exercise, weight, reps, next_weight,
                       min_reps, max_reps, require_pr)


@mcp.tool()
def progression_set(exercise: str, verdict: Verdict, next_weight: float, next_reps: int,
                    direction: Direction,
                    note: str = "", workout_id: Optional[int] = None) -> dict:
    """Judge one lift for the session just trained (every trained lift gets one at end).

    Args:
        exercise: Lift name.
        verdict: One of hit, miss, hold, baseline.
        next_weight: Target weight next time under comparable conditions.
        next_reps: Target reps next time under comparable conditions.
        direction: One of up, flat, down.
        note: Optional note.
        workout_id: Defaults to the open workout; pass an id to backfill a closed one.
    """
    return call_domain(_progression.set_progression, exercise, verdict, next_weight, next_reps,
               direction, note, workout_id)


@mcp.tool()
def progression_show(exercise: str = "") -> dict:
    """Progression state, one lift or all.

    Args:
        exercise: Optional lift name.
    """
    return call_domain(_progression.get_progression, exercise or None)


@mcp.tool()
def goal_add(exercise: str, target_e1rm: float, deadline: str, desc: str = "",
             start_e1rm: Optional[float] = None, evidence: str = "") -> dict:
    """Declare a goal: trajectory numbers become the strong prior for planning.

    Args:
        exercise: Lift name.
        target_e1rm: Target e1RM.
        deadline: Deadline date.
        desc: Optional description.
        start_e1rm: Optional starting e1RM (defaults to current best).
        evidence: Why this goal was set (stored with the state change).
    """
    return call_domain(_goals.add_goal, exercise, target_e1rm, deadline, desc, start_e1rm, evidence)


@mcp.tool()
def goal_show(goal_id: int = 0) -> dict:
    """Goal trajectories and progress.

    Args:
        goal_id: Optional single goal id (0 means all active goals).
    """
    return call_domain(_goals.get_goal, goal_id or None)


@mcp.tool()
def goal_rewrite(goal_id: int, evidence: str = "") -> dict:
    """Recut a goal trajectory after a session moved it.

    Args:
        goal_id: Exact goal id.
        evidence: Which logged result caused the rewrite (stored with the state change).
    """
    return call_domain(_goals.rewrite_goal, goal_id, evidence)


@mcp.tool()
def goal_drop(goal_id: int, evidence: str = "") -> dict:
    """Drop a goal.

    Args:
        goal_id: Exact goal id.
        evidence: Why the goal was dropped (stored with the state change).
    """
    return call_domain(_goals.drop_goal, goal_id, evidence)


# === autoreg ===


@mcp.tool()
def autoreg_apply(day: str, slot: int, to_movements: str, to_sets: int,
                  evidence: str, from_movements: str = "") -> dict:
    """The single entry point for autonomous program edits (trims, adds, swaps).
    Runs the PROGRAMMING.md autoregulation pass first; refuses without permission,
    on holds, on from-guard mismatch, or below MEV.

    Args:
        day: Split day name.
        slot: Slot number.
        to_movements: New movement expression.
        to_sets: New set count.
        evidence: Quoted reason for the change.
        from_movements: Expected current movements (concurrent-edit guard).
    """
    return call_domain(_autoreg.apply_autoreg, day, slot, to_movements, to_sets,
               evidence, from_movements or None)


@mcp.tool()
def autoreg_log() -> dict:
    """Autonomous change ledger."""
    return call_domain(_autoreg.list_autoreg_changes)


@mcp.tool()
def autoreg_revert(change_id: int) -> dict:
    """Restore a change's before-state exactly and clear matching holds.

    Args:
        change_id: Exact autoreg change id.
    """
    return call_domain(_autoreg.revert_autoreg_change, change_id)


# === history and observations (review-mode tools, never pulled in bulk at session start) ===


@mcp.tool()
def history_list(domain: HistoryDomain, subject: str = "", since: str = "",
                 until: str = "") -> dict:
    """State-change transitions for one domain, oldest first, with before/after evidence.

    Args:
        domain: One of program, priority, goal, deload, rule, rotation.
        subject: Optional domain-scoped id (program "active:Day", muscle, exercise, rule id).
        since: Optional start date yyyy-mm-dd.
        until: Optional end date yyyy-mm-dd.
    """
    return call_domain(_history.list_changes, domain, subject, since, until)


@mcp.tool()
def history_get(change_id: int) -> dict:
    """One state transition with parsed before/after payloads and evidence.

    Args:
        change_id: Exact state-change id.
    """
    return call_domain(_history.get_change, change_id)


@mcp.tool()
def history_state(domain: HistoryDomain, subject: str, at: str = "") -> dict:
    """Reconstruct domain state as of a date. Subject is required: an empty
    subject would fold unrelated subjects into one misleading state.
    Pre-history dates report unknown, never a guess.

    Args:
        domain: One of program, priority, goal, deload, rule, rotation.
        subject: Domain-scoped id: program "active:Day", muscle, exercise, rule id,
            "rotation" or "anchor".
        at: Date yyyy-mm-dd, defaults to today.
    """
    return call_domain(_history.state_at, domain, subject, at or None)


@mcp.tool()
def history_revert(change_id: int, evidence: str = "") -> dict:
    """Create the inverse transition of a recorded change. History is append-only:
    the original row stands, the inverse is a new row pointing back.

    Args:
        change_id: Exact state-change id.
        evidence: Why the change is being undone.
    """
    return call_domain(_history.revert_change, change_id, evidence)


@mcp.tool()
def observe(metric: ObserveMetric, subject: str = "", since: str = "",
            until: str = "") -> dict:
    """One deterministic semantic observation over a date range, with provenance.

    Args:
        metric: One of lift_trend, muscle_volume, program_activity, goal_trajectory,
            adherence_summary, bodyweight_trend.
        subject: Metric-scoped id (exercise for lift_trend/goal_trajectory,
            muscle for muscle_volume, program day subject for program_activity).
        since: Optional start date yyyy-mm-dd (defaults to 90 days ago).
        until: Optional end date yyyy-mm-dd (defaults to today).
    """
    return call_domain(_observations.observe, metric, subject, since, until)


# === analysis and configuration ===


@mcp.tool()
def audit_data() -> dict:
    """Full data quality check per docs/AUDIT.md."""
    return call_domain(_audit.run_audit)


@mcp.tool()
def doctor() -> dict:
    """Validate constants, DB, dashboard, and dump consistency."""
    return call_domain(_audit.run_doctor)


@mcp.tool()
def constants_show(key: str = "") -> dict:
    """Single source of truth for muscles, MEV/MAV/MRV, thresholds. My logged
    data beats SCIENCE.md defaults for my lifts; these defaults beat instinct.

    Args:
        key: Optional dotted key (e.g. muscles.chest, thresholds).
    """
    return call_domain(_constants.get_constants, key or None)


@mcp.tool()
def constants_validate() -> dict:
    """Validate constants.json structurally."""
    return call_domain(_constants.check_constants)


@mcp.tool()
def constants_set(key: str, value: str) -> dict:
    """Edit one constants key (never by hand).
    Logged to the audit log with timestamp and args.

    Args:
        key: Dotted key to set.
        value: JSON-encoded new value (a JSON string holds a plain string).
    """
    from reps.auditlog import log_destructive
    log_destructive("constants_set", {"key": key, "value": value})
    return call_domain(_constants.set_constant, key, value)


# === snapshot and sync ===


@mcp.tool()
def snapshot_export() -> dict:
    """Full validated dashboard payload (current state, no per-date history
    bundles; those serve on demand). For the dashboard file only, never pulled in bulk into chat.
    """
    return call_domain(_sync.export_snapshot)


@mcp.tool()
def sync_push(force: bool = False) -> dict:
    """Push the validated snapshot to the hosted dashboard and dump workouts.sql
    for git history. Pull-first with ETags: a stale base aborts with 412 unless forced.
    Force pushes are logged to the audit log with timestamp and args.

    Args:
        force: Overwrite deliberately after reconciling a 412.
    """
    if force:
        from reps.auditlog import log_destructive
        log_destructive("sync_push", {"force": force})
    return call_domain(_sync.push_snapshot, force)


@mcp.tool()
def maintenance_dump() -> dict:
    """Re-write workouts.sql from the live DB without syncing (recovery and drift fixes)."""
    return call_domain(_sync.dump_sql)


@mcp.tool()
def maintenance_restore(force: bool = False) -> dict:
    """Rebuild the live DB from workouts.sql into a temp file first, replacing
    only after verification. Refuses with an open workout unless forced.
    Every invocation is logged to the audit log with timestamp and args.

    Args:
        force: Restore despite an open workout.
    """
    from reps.auditlog import log_destructive
    log_destructive("maintenance_restore", {"force": force})
    return call_domain(_sync.restore_sql, force)
