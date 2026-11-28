#!/usr/bin/env python3
"""Coach notes: deterministic warning sentences, worst first."""

from datetime import date, timedelta


def _signals(log):
    return log.export_snapshot()["signals"]


def _done(c, day, *exercises):
    cur = c.execute("INSERT INTO workouts (date, status, notes) VALUES (?, 'done', '')", (day,))
    for ex in exercises:
        cur2 = c.execute("INSERT INTO sets (workout_id, exercise, weight, reps, note, created) "
                         "VALUES (?, ?, 100, 5, '', datetime('now'))", (cur.lastrowid, ex))
        pass
    c.commit()


def _judge(c, wid, exercise, verdict):
    c.execute("INSERT INTO progression (workout_id, exercise, verdict, next_weight, next_reps, direction, note, created) "
              "VALUES (?, ?, ?, 80, 5, 'flat', '', datetime('now'))", (wid, exercise, verdict))
    c.commit()


def test_thin_history_reports_info_only(log_module):
    log = log_module
    c = log.conn()
    from reps.blocks import correct_block, current_block

    today = date.today().isoformat()
    correct_block(current_block(c, today)["id"], start_date=today)
    log.set_exercise_mapping("bench", "chest")
    _done(c, today, "bench")
    signals = _signals(log)
    assert len(signals) == 1
    assert signals[0]["severity"] == "info"
    assert "not enough history" in signals[0]["text"]


def test_volume_miss_and_streak_ordering(log_module):
    log = log_module
    c = log.conn()
    log.set_exercise_mapping("bench", "chest")
    for weeks_ago in range(8):
        day = (date.today() - timedelta(weeks=weeks_ago) - timedelta(days=date.today().weekday())).isoformat()
        _done(c, day, "bench")
    signals = _signals(log)
    by_sev = [s["severity"] for s in signals]
    assert by_sev == sorted(by_sev, key=lambda s: {"high": 0, "medium": 1, "low": 2, "info": 3}[s])
    assert any(s["severity"] == "high" for s in signals)
    assert any(s["severity"] == "medium" and "chest" in s["text"] and "under MEV" in s["text"]
               for s in signals)


def test_miss_streak_and_break_lines(log_module):
    log = log_module
    c = log.conn()
    log.set_exercise_mapping("bench", "chest")
    log.set_exercise_mapping("row", "back")
    d1 = (date.today() - timedelta(days=10)).isoformat()
    d2 = (date.today() - timedelta(days=9)).isoformat()
    split = log.set_split("Upper A", 1, "bench", 1)
    c.execute("UPDATE state_change SET date = ? WHERE id = ?", (d1, split["change_id"]))
    for d in (d1, d2):
        cur = c.execute("INSERT INTO workouts (date, status, notes) VALUES (?, 'done', '')", (d,))
        cur2 = c.execute("INSERT INTO sets (workout_id, exercise, weight, reps, note, created) "
                         "VALUES (?, 'bench', 100, 5, '', datetime('now'))", (cur.lastrowid,))
        pass
        _judge(c, cur.lastrowid, "bench", "miss")
    c.commit()
    signals = _signals(log)
    assert any("2 misses running" in s["text"] for s in signals)
    assert any("since last session" in s["text"] for s in signals)


def test_finished_signals_stay_with_the_block_and_live_uses_complete_rotations(tmp_db):
    import reps
    from reps.blocks import close_block, start_block

    def day(ago):
        return (date.today() - timedelta(days=ago)).isoformat()

    c = reps.conn()
    reps.set_exercise_mapping("bench", "chest")
    reps.set_split("Upper A", 1, "bench", 2)
    reps.set_rotation(["Upper A", *([None] * 7)])
    start_block(day(40), [])
    for ago in (40, 32, 24, 16):
        _done(c, day(ago), "bench")
    close_block(day(9), "Bench was flat.")
    snapshot = reps.export_snapshot()
    assert snapshot["signals"] == []
    archived = snapshot["blocks"][0]["signals"]
    assert any("bench: estimated 1RM stalled" in item["text"] for item in archived)
    assert any("chest: under MEV in 4 of 4" in item["text"] for item in archived)

    start_block(day(2), [])
    _done(c, day(1), "bench")
    snapshot = reps.export_snapshot()
    assert snapshot["blocks"][0]["signals"] == archived
    assert any("chest: current split programs 2 sets" in item["text"] for item in snapshot["signals"])
    assert any("0 complete 8-day windows" in item["text"] for item in snapshot["signals"])
    assert not any("chest: under MEV in" in item["text"] for item in snapshot["signals"])
    assert reps.get_plan()["volume"]["muscles"]["chest"]["rotation_sets"] == []
