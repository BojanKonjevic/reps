# ISSUES.md

Running log of problems noticed during sessions that need fixing later. Each entry: date, one-line summary, example/trigger, severity.

Severity: high (blocks logging/analysis), medium (wrong but workaroundable), low (cosmetic/nice-to-have).

---

## Template for new entries:

- YYYY-MM-DD: [severity] Summary
  Example: what was said vs what happened
  Fix: brief note on what needs changing

---

## Entries

- 2026-11-19: [medium] Prescribed a higher rep target on a later set after the first set faded
  Example: hack squat 107x7 first set, I called 102x8 for set 2, implying the later set should beat the earlier one in reps
  Fix: later sets after a fade get same or lower reps at same or lower load, never a higher rep target. Rule 14 already says later sets fade, the prescription logic needs to follow it.
- 2026-12-27: [medium] Prescribed a higher rep target on a later set after a fade, repeat of Nov 19
  Example: pec deck 107.5x10 then 107.5x7, I called set 3 at 107.5x11
  Fix: later set calls never exceed the previous set reps at the same load, and never a higher load after a fade. LOGGING rule 14 and active rule 14 already cover this, follow them.
- 2026-12-27: [medium] Surfacing equipment trivia visible in front of the user in next-exercise reminders
  Example: after pec deck I added "stack micros are .625" to the cable lat raise call. Agents also repeat that face pull is on a separate stack every time it comes up. Both are readable off the machine in front of him.
  Fix: in next-exercise reminders only say things he would have to remember from before or look up in the app, weight and reps targets and prior results are the model. Do not repeat machine facts visible at the gym (micro increments, separate stack, stack labels). Setup choices he set previously (cable height, seat) are memory-only and should surface once in the next-exercise reminder, machine-printed facts may not. Overcorrected Dec 27: omitted the overhead cable extension cable height setup (just under height 8) from its reminder.
- 2026-12-28: [medium] Repeat of both 2026-12-27 issues in one session
  Example: after leg extension 117x12 then 117x9 I called set 3 at 117x11, a higher rep target than the previous set at the same load. Next-exercise reminders repeated machine trivia (leg extension pin after 110, seated leg curl stack steps, leg press usable loads).
  Fix: later set calls never exceed the previous set reps at the same load and never raise load after a fade. Next-exercise reminders carry only weight, reps, prior results, and memory-only setup choices.
