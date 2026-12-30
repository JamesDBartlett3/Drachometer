#!/usr/bin/env python3
"""Tests for how API calls in transcripts become the usage of turns."""

import json
import os
import sqlite3
import sys
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mesh  # noqa: E402
from test_machines import new_db, total  # noqa: E402
from test_mesh import common, hook, mesh  # noqa: E402

OPUS, SONNET = "claude-opus-5-6", "claude-sonnet-5-6"


class TranscriptTestCase(test_mesh.MeshTestBase):
    def setUp(self):
        super().setUp()
        self.project = self.tmp / "projects" / "repo"
        self.project.mkdir(parents=True)
        for module, name, value in (
                (common, "PROJECTS_DIR", self.tmp / "projects"),
                (common, "FINAL_MESSAGE_WAIT", 0),
                (hook, "TURN_STATE_PATH", self.tmp / "turn-state.json"),
                (hook, "LOG_PATH", self.tmp / "hook.log")):
            self.addCleanup(setattr, module, name, getattr(module, name))
            setattr(module, name, value)
        self.conn = mesh.connect(new_db(self.tmp / "usage.db"))
        self.addCleanup(self.conn.close)
        self.me = common.prepare_database(self.conn)["machine_id"]
        self.clock = datetime.now(timezone.utc)

    def _time(self, ago: float = 0) -> str:
        return (self.clock - timedelta(seconds=ago)).isoformat(timespec="milliseconds") \
            .replace("+00:00", "Z")

    def _write(self, *entries, session="s", subagent=None, mode="a"):
        path = self.project / f"{session}.jsonl"
        if subagent:
            path = self.project / session / "subagents" / f"agent-{subagent}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
        with path.open(mode, encoding="utf-8") as fh:
            fh.writelines(json.dumps(entry) + "\n" for entry in entries)
        return path

    def _prompt(self, ago=0.0):
        return {"type": "user", "timestamp": self._time(ago), "message": {"content": "hi"}}

    def _result(self, ago=0.0):
        return {"type": "user", "timestamp": self._time(ago),
                "message": {"content": [{"type": "tool_result", "content": '"type":"user"'}]}}

    def _reply(self, message_id, output, ago=0.0, model=OPUS, stop="tool_use"):
        return {"type": "assistant", "timestamp": self._time(ago), "message": {
            "id": message_id, "model": model, "stop_reason": stop,
            "usage": {"input_tokens": 1, "output_tokens": output,
                      "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10}}}

    def _stop(self, session="s", ago=None, **kwargs):
        hook.handle_stop(self.conn, {
            "session_id": session, "transcript_path": str(self.project / f"{session}.jsonl")},
            self.me, **kwargs)
        if ago is not None:  # as if it had happened then
            turn_id = self.conn.execute(
                "SELECT turn_id FROM turns WHERE session_id = ? AND instr(turn_id, '#') = 0"
                " ORDER BY recorded_at DESC, id DESC LIMIT 1", (session,)).fetchone()[0]
            self.conn.execute(
                "UPDATE turns SET recorded_at = ? WHERE session_id = ?"
                " AND (turn_id = ? OR substr(turn_id, 1, length(?) + 1) = ? || '#')",
                (self._time(ago).replace("Z", "+00:00"), session, turn_id, turn_id, turn_id))
            self.conn.commit()

    def _catch_up(self, checked=None):
        return common.catch_up_with_transcripts(
            self.conn, self.me, {} if checked is None else checked)

    def _turns(self, columns="turn_id, output_tokens"):
        return self.conn.execute(f"SELECT {columns} FROM turns ORDER BY recorded_at, id").fetchall()


class StopUsageTest(TranscriptTestCase):
    def test_every_call_of_a_turn_counts_once(self):
        # A tool result is a user line too; it must not start the count over.
        self._write(self._prompt(9), self._reply("m1", 5, 8), self._reply("m1", 5, 8),
                    self._result(7), self._reply("m2", 7, 6), self._result(5),
                    self._reply("m3", 11, 4, stop="end_turn"))
        self._stop()
        self.assertEqual(
            self._turns("turn_id, input_tokens, output_tokens, cache_read_tokens,"
                        " cache_creation_tokens, stop_reason"),
            [("turn-3", 3, 23, 300, 30, "end_turn")])
        self.assertEqual(total(self.conn, "turns, output_tokens"), (1, 23))

    def test_waits_for_the_final_message(self):
        common.FINAL_MESSAGE_WAIT = 5
        self._write(self._prompt(9), self._reply("m1", 5, 8), self._result(7))

        def append_final():
            self.clock = datetime.now(timezone.utc)
            self._write(self._reply("m2", 7, stop="end_turn"), self._prompt())

        timer = threading.Timer(0.2, append_final)
        timer.start()
        started = time.monotonic()
        self._stop()
        timer.join()
        self.assertEqual(self._turns(), [("turn-2", 12)])
        self.assertLess(time.monotonic() - started, 4)
        self.clock = datetime.now(timezone.utc)
        self._write(self._reply("m3", 100, stop="end_turn"))
        self._stop()
        self.assertEqual(self._turns(), [("turn-2", 12), ("turn-3", 100)])

    def test_a_message_that_came_too_late_goes_to_its_own_turn(self):
        self._write(self._prompt(90), self._reply("m1", 5, 80), self._result(70))
        self._stop(ago=60)
        self._write(self._reply("m2", 7, 61, stop="end_turn"), self._prompt(50),
                    self._reply("m3", 100, 40, stop="end_turn"))
        self._stop(replicate=True)
        self.assertEqual(self._turns(), [("turn-2", 12), ("turn-3", 100)])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (2, 112))
        # Both turns are sent, but only the new one says how fast events spread.
        events = self.conn.execute(
            "SELECT event_id, created_at FROM oplog ORDER BY lamport DESC").fetchall()
        self.assertEqual(len(events), 2)
        later = (self.clock + timedelta(seconds=9)).isoformat()
        repaired = [("again", events[1][1]), ("new", events[0][1])]
        self.assertEqual(mesh._newly_recorded(repaired), [("new", events[0][1])])
        self.assertEqual(len(mesh._newly_recorded([("next", later), *repaired])), 2)

    def test_subagents_count_and_other_models_are_kept_apart(self):
        self._write(self._prompt(9), self._reply("m1", 5, 8), self._result(3),
                    self._reply("m2", 7, 2, stop="end_turn"))
        self._write(self._prompt(8), self._reply("a1", 1000, 7, SONNET),
                    self._reply("a2", 30, 6, stop="end_turn"), subagent="x")
        self._stop(replicate=True)
        self.assertEqual(
            self._turns("turn_id, output_tokens, session_start,"
                        " (SELECT model_key FROM models m WHERE m.id = model_id)"),
            [("turn-2", 42, 1, OPUS), (f"turn-2#{SONNET}", 1000, 0, SONNET)])
        self.assertEqual(
            self.conn.execute("SELECT model_key, turns, session_starts, output_tokens "
                              "FROM usage_hourly ORDER BY 1").fetchall(),
            [(OPUS, 1, 1, 42), (SONNET, 0, 0, 1000)])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM oplog").fetchone(), (2,))

    def test_a_subagent_that_finishes_later_counts_toward_the_next_turn(self):
        self._write(self._prompt(90), self._reply("m1", 5, 80, stop="end_turn"))
        self._stop(ago=60)
        self._write(self._reply("a1", 1000, 50, SONNET), subagent="x")
        self._write(self._prompt(40), self._reply("m2", 7, 30, stop="end_turn"))
        self._stop()
        self.assertEqual(self._turns(),
                         [("turn-1", 5), ("turn-2", 7), (f"turn-2#{SONNET}", 1000)])

    def test_a_repeated_stop_moves_all_rows_of_the_turn(self):
        self._write(self._prompt(9), self._reply("m1", 5, 8),
                    self._reply("m2", 9, 7, SONNET), self._reply("m3", 1, 6, stop="end_turn"))
        self._stop(ago=5)
        self._stop()
        self.assertEqual(self._turns(), [("turn-1", 6), (f"turn-1#{SONNET}", 9)])
        self.assertEqual(len(set(self._turns("recorded_at"))), 1)
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (1, 15))

    def test_stop_with_ago_only_moves_the_latest_turn_and_its_models(self):
        self._write(self._prompt(90), self._reply("m1", 5, 80),
                    self._reply("m2", 9, 70, SONNET),
                    self._reply("m3", 1, 65, stop="end_turn"))
        self._stop(ago=60)
        first = dict(self._turns("turn_id, recorded_at"))
        self._write(self._prompt(50), self._reply("m4", 7, 40),
                    self._reply("m5", 11, 30, SONNET),
                    self._reply("m6", 1, 25, stop="end_turn"))
        self._stop(ago=20)
        times = dict(self._turns("turn_id, recorded_at"))
        self.assertEqual({key: times[key] for key in first}, first)
        self.assertEqual(times["turn-2"], self._time(20).replace("Z", "+00:00"))
        self.assertEqual(times[f"turn-2#{SONNET}"], times["turn-2"])

    def test_a_stop_reads_and_moves_a_turn_under_one_write_lock(self):
        other = sqlite3.connect(self.tmp / "usage.db", timeout=0)
        self.addCleanup(other.close)
        real = common.waiting_turn
        self.addCleanup(setattr, common, "waiting_turn", real)
        looked = []

        def look_while_another_writes(*args):
            with self.assertRaises(sqlite3.OperationalError):
                other.execute("UPDATE mesh_meta SET value = value")
            looked.append(True)
            return real(*args)

        common.waiting_turn = look_while_another_writes
        self._write(self._prompt(9), self._reply("m1", 5, 8, stop="end_turn"))
        self._stop()
        self.assertTrue(looked)

    def test_an_unreadable_transcript_still_records_the_turn(self):
        self._stop(session="gone")
        self.assertEqual(self._turns("session_id, output_tokens"), [("gone", 0)])

    def test_error_messages_are_not_calls(self):
        self._write(self._prompt(9), self._reply("m1", 5, 8),
                    self._reply("e1", 0, 7, "<synthetic>", stop="stop_sequence"))
        transcript = common.read_transcript(self.project / "s.jsonl")
        self.assertEqual([c.message_id for c in transcript.calls], ["m1"])
        self.assertTrue(transcript.finished)


class ForkedSessionTest(TranscriptTestCase):
    def setUp(self):
        super().setUp()
        history = [self._prompt(900), self._reply("m1", 5, 800, stop="end_turn")]
        self._write(*history)
        self._stop(ago=700)
        self._write(*history, self._prompt(600), self._reply("f1", 7, 500, stop="end_turn"),
                    session="fork")
        self._stop(session="fork", ago=400)

    def test_copied_history_is_not_counted_again(self):
        expected = [("s", 5), ("fork", 7)]
        self.assertEqual(self._turns("session_id, output_tokens"), expected)
        self._catch_up()
        self.assertEqual(self._turns("session_id, output_tokens"), expected)

    def test_a_first_turn_with_two_models_is_still_the_first(self):
        self._write(self._prompt(900), self._reply("m1", 5, 800, stop="end_turn"),
                    self._prompt(600), self._reply("g1", 7, 500, SONNET),
                    self._reply("g2", 8, 490, stop="end_turn"), session="fork2")
        self._stop(session="fork2", ago=400)
        self._write(self._prompt(300), self._reply("g3", 9, 200, stop="end_turn"), session="fork2")
        self._stop(session="fork2")
        self.assertEqual(self.conn.execute("SELECT SUM(output_tokens) FROM turns "
                                           "WHERE session_id = 'fork2'").fetchone(), (24,))

    def test_the_original_keeps_its_calls(self):
        self._write(self._prompt(300), self._reply("m2", 9, 200, stop="end_turn"))
        self._stop()
        self._write(self._prompt(300), self._reply("f2", 20, 100, stop="end_turn"), session="fork")
        self._stop(session="fork")
        self._catch_up()
        self.assertEqual(
            self.conn.execute("SELECT session_id, SUM(output_tokens) FROM turns "
                              "GROUP BY 1 ORDER BY 1").fetchall(), [("fork", 27), ("s", 14)])


class CatchUpTest(TranscriptTestCase):
    def _old_turn(self, number, ago, tokens=0, session="s", machine=None):
        self.conn.execute(
            "INSERT INTO turns (session_id, turn_id, recorded_at, output_tokens, machine_id,"
            " session_start, tool_counts, cwd) VALUES (?, ?, ?, ?, ?, 0, '{}', '/w')",
            (session, f"turn-{number}", self._time(ago).replace("Z", "+00:00"), tokens,
             machine or self.me))
        common.refresh_hourly_totals(self.conn, self.me)
        self.conn.commit()

    def test_turns_from_older_releases_are_repaired_once(self):
        self._old_turn(2, 700, tokens=7)  # only its last call
        self._old_turn(3, 500)            # its only call came too late
        self._write(self._prompt(900), self._reply("m1", 5, 850), self._result(820),
                    self._reply("m2", 7, 800, stop="end_turn"), self._prompt(600),
                    self._reply("m3", 9, 501, stop="end_turn"))
        seen = []
        self.assertEqual(common.catch_up_with_transcripts(
            self.conn, self.me, {}, lambda conn, ids: seen.extend(ids)), 2)
        self.assertEqual(self._turns(), [("turn-2", 12), ("turn-3", 9)])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (2, 21))
        self.assertEqual(len(seen), 2)
        self.assertEqual(self._catch_up(), 0)

    def test_calls_are_matched_by_normalized_turn_timestamps(self):
        cases = (
            ("2026-01-01T11:00:00+02:00", "2026-01-01T10:00:00+00:00",
             "2026-01-01T08:30:00+00:00", "2026-01-01T09:30:00+00:00"),
            ("invalid", "2026-01-01T10:00:00+00:00",
             "1970-01-01T00:00:00+00:00", "2026-01-01T09:30:00+00:00"),
        )
        for first, second, call1, call2 in cases:
            with self.subTest(first=first):
                self.conn.execute("DELETE FROM turns")
                self.conn.executemany(
                    "INSERT INTO turns (session_id, turn_id, recorded_at, machine_id)"
                    " VALUES ('s', ?, ?, ?)",
                    [("turn-1", first, self.me), ("turn-2", second, self.me)])
                calls = [common.ApiCall("m1", call1, OPUS, (1, 5, 0, 0), None, False),
                         common.ApiCall("m2", call2, OPUS, (1, 7, 0, 0), None, False)]
                common.update_session_usage(self.conn, self.me, "s", calls)
                self.assertEqual(self.conn.execute(
                    "SELECT turn_id, output_tokens FROM turns ORDER BY turn_id").fetchall(),
                    [("turn-1", 5), ("turn-2", 7)])

    def test_only_changed_transcripts_are_read(self):
        self._old_turn(1, 500)
        path = self._write(self._prompt(900), self._reply("m1", 5, 800, stop="end_turn"))
        checked = {}
        self.assertEqual(self._catch_up(checked), 1)
        self.addCleanup(setattr, common, "read_transcript", common.read_transcript)
        common.read_transcript = lambda *args: self.fail("read again")
        self._catch_up(checked)
        long_ago = time.time() - 10 * common.INTERRUPTED_AFTER
        os.utime(path, (long_ago, long_ago))
        self._catch_up()  # a restarted server goes by the time of the last pass

    def test_an_interrupted_turn_is_recorded_once_nothing_follows(self):
        self._old_turn(1, 9000, tokens=5)
        self._write(self._prompt(9900), self._reply("m1", 5, 9800, stop="end_turn"),
                    self._prompt(8000), self._reply("m2", 70, 7000))
        self.conn.execute(
            "INSERT INTO tool_calls (session_id, turn_id, recorded_at, tool_name)"
            " VALUES ('s', 'turn-2', ?, 'Bash')", (self._time(6990).replace("Z", "+00:00"),))
        self.conn.commit()
        self.assertEqual(self._catch_up(), 2)  # completes turn-1 as well
        self.assertEqual(self._catch_up(), 0)
        self.assertEqual(self._turns("turn_id, output_tokens, tool_counts, stop_reason, cwd")[1:],
                         [("interrupted-m2", 70, '{"Bash":1}', "interrupted", "/w")])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (2, 75))
        # The session can still be resumed; that is a new turn.
        self._write(self._prompt(20), self._reply("m3", 1, 10, stop="end_turn"))
        self._stop()
        self._catch_up()
        self.assertEqual([t[1] for t in self._turns()], [5, 70, 1])

    def test_a_session_interrupted_in_its_first_turn_is_recorded(self):
        path = self._write({**self._prompt(8000), "cwd": "/w", "gitBranch": "main"},
                           self._reply("m1", 70, 7000))
        self.conn.execute(
            "INSERT INTO tool_calls (session_id, turn_id, recorded_at, tool_name)"
            " VALUES ('s', 'turn-1', ?, 'Bash')", (self._time(6990).replace("Z", "+00:00"),))
        self.conn.commit()
        self.assertEqual(self._catch_up(), 0)  # just written, so it may still be running
        quiet = time.time() - 1.5 * common.INTERRUPTED_AFTER
        os.utime(path, (quiet, quiet))
        self.assertEqual(self._catch_up(), 1)
        self.assertEqual(self._catch_up(), 0)
        self.assertEqual(
            self._turns("turn_id, output_tokens, tool_counts, cwd, git_branch, session_start"),
            [("interrupted-m1", 70, '{"Bash":1}', "/w", "main", 1)])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(session_starts), SUM(output_tokens)"),
                         (1, 1, 70))

    def test_a_turn_that_waited_on_the_user_is_still_one_turn(self):
        path = self._write(self._prompt(8000), self._reply("m1", 7, 7000))
        self.conn.execute(
            "INSERT INTO tool_calls (session_id, turn_id, recorded_at, tool_name)"
            " VALUES ('s', 'turn-1', ?, 'Read')", (self._time(6990).replace("Z", "+00:00"),))
        self.conn.commit()
        quiet = time.time() - 1.5 * common.INTERRUPTED_AFTER
        os.utime(path, (quiet, quiet))
        self.assertEqual(self._catch_up(), 1)  # looks interrupted
        self._write(self._result(5000), self._reply("m2", 9, 4000))  # answered, waits again
        self._catch_up()
        self.assertEqual(self._turns(), [("interrupted-m1", 16)])
        self._write(self._result(5), self._reply("m3", 11, 1, stop="end_turn"))
        self._stop()
        self._stop()  # Stop can fire again for the same turn
        self._catch_up()
        self.assertEqual(self._turns("turn_id, output_tokens, stop_reason, tool_counts"),
                         [("interrupted-m1", 27, "end_turn", '{"Read":1}')])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (1, 27))

    def test_a_resumed_turn_stopped_by_hand_is_still_one_turn(self):
        self._old_turn(1, 20000, tokens=5)
        self._write(self._prompt(20100), self._reply("m0", 5, 20050, stop="end_turn"),
                    self._prompt(9000), self._reply("m1", 7, 8900))
        self._catch_up()  # written off while it waited
        stopped = {"type": "user", "timestamp": self._time(7000), "message": {
            "content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        self._write(self._result(7200), self._reply("m2", 9, 7100), stopped)
        self._catch_up()
        self.assertEqual(self._turns(), [("turn-1", 5), ("interrupted-m1", 16)])

    def test_a_prompt_queued_behind_a_resumed_turn_starts_its_own(self):
        self._old_turn(1, 20000, tokens=5)
        self._write(self._prompt(20100), self._reply("m0", 5, 20050, stop="end_turn"),
                    self._prompt(9000), self._reply("m1", 7, 8900))
        self._catch_up()  # written off while it waited
        self._write(self._result(9), self._reply("m2", 9, 5, stop="end_turn"))
        self._stop(ago=5)  # recorded at its final reply
        # queued while that reply was still being written, so stamped no later
        self._write(self._prompt(6), self._reply("m3", 1, 1, stop="end_turn"))
        self._stop()
        self.assertEqual(self._turns(),
                         [("turn-1", 5), ("interrupted-m1", 16), ("turn-4", 1)])

    def test_a_waiting_turn_that_moves_on_leaves_its_old_hour(self):
        self.conn.execute(
            "INSERT INTO turns (session_id, turn_id, recorded_at, machine_id)"
            " VALUES ('s', 'turn-1', '2026-01-01T09:10:00+00:00', ?)", (self.me,))

        def call(message_id, clock, output):
            return common.ApiCall(message_id, f"2026-01-01T{clock}:00+00:00", OPUS,
                                  (0, output, 0, 0), None, False)

        for calls in ([call("m1", "09:05", 5), call("m2", "09:30", 70)],
                      # turn-1 grows too, so the old hour is recounted in the same pass
                      [call("m1", "09:05", 6), call("m2", "09:30", 70), call("m3", "11:00", 1)]):
            common.update_session_usage(self.conn, self.me, "s", calls,
                                        record_interrupted=True, prompts=[])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (2, 77))

    def test_moving_a_turn_keeps_what_its_hour_counted_besides(self):
        calls = [common.ApiCall("m1", "2026-01-01T09:30:00+00:00", OPUS, (0, 70, 0, 0), None, False)]
        self.conn.execute(
            "INSERT INTO turns (session_id, turn_id, recorded_at, machine_id)"
            " VALUES ('s', 'turn-1', '2026-01-01T08:00:00+00:00', ?)", (self.me,))
        common.update_session_usage(self.conn, self.me, "s", calls,
                                    record_interrupted=True, prompts=[])
        # as recovered from a peer: the hour also held a turn this database lost
        self.conn.execute("UPDATE usage_hourly SET turns = 2, output_tokens = 170"
                          " WHERE hour = '2026-01-01T09'")
        calls.append(common.ApiCall("m2", "2026-01-01T11:00:00+00:00", OPUS, (0, 1, 0, 0),
                                    None, False))
        common.update_session_usage(self.conn, self.me, "s", calls,
                                    record_interrupted=True, prompts=[])
        self.assertEqual(self.conn.execute(
            "SELECT SUM(turns), SUM(output_tokens) FROM usage_hourly"
            " WHERE hour >= '2026-01-01T09' AND hour < '2026-01-02'").fetchone(), (2, 171))

    def test_a_running_turn_is_left_alone(self):
        self._old_turn(1, 900, tokens=5)
        self._write(self._prompt(990), self._reply("m1", 5, 980, stop="end_turn"),
                    self._prompt(800), self._reply("m2", 70, 700))
        self._catch_up()
        self.assertEqual(self._turns(), [("turn-1", 5)])

    def test_an_unreadable_subagent_leaves_the_first_pass_open(self):
        self._old_turn(1, 500)
        self._write(self._prompt(900), self._reply("m1", 5, 800, stop="end_turn"))
        (self.project / "s" / "subagents" / "agent-x.jsonl").mkdir(parents=True)
        self._catch_up()
        self.assertIsNone(common.get_meta(self.conn, common.TRANSCRIPTS_READ_KEY))

    def test_usage_never_shrinks(self):
        self._old_turn(1, 500, tokens=1000)
        self._write(self._prompt(900), self._reply("m1", 5, 800, stop="end_turn"))
        self.assertEqual(self._catch_up(), 0)
        self.assertEqual(self._turns(), [("turn-1", 1000)])

    def test_purged_usage_does_not_come_back(self):
        day = 24 * 3600
        self._write(self._prompt(40 * day + 9), self._reply("m1", 5, 40 * day + 1, stop="end_turn"),
                    self._prompt(100), self._reply("m2", 7, 90, stop="end_turn"))
        self._old_turn(1, 40 * day)
        self._old_turn(2, 80)
        self.assertEqual(self._catch_up(), 2)
        hook.purge_old_records(self.conn, 30)
        self.assertEqual(self._catch_up(), 0)
        self.assertEqual(self._turns(), [("turn-2", 7)])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (2, 12))

    def test_old_turns_are_repaired_before_the_first_purge(self):
        day = 24 * 3600
        self._write(self._prompt(40 * day + 9), self._reply("m1", 5, 40 * day + 5),
                    self._result(40 * day + 3),
                    self._reply("m2", 7, 40 * day + 1, stop="end_turn"))
        self._old_turn(3, 40 * day, tokens=7)  # only its last call
        hook.purge_old_records(self.conn, 30)  # before the server ever read a transcript
        self.assertEqual(self._turns(), [])
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (1, 12))

    def test_nothing_is_purged_if_the_repair_fails(self):
        day = 24 * 3600
        self._write(self._prompt(40 * day + 9),
                    self._reply("m1", 12, 40 * day + 1, stop="end_turn"))
        self._old_turn(1, 40 * day, tokens=7)

        def unreadable(*args, **kwargs):
            raise OSError("locked by another program")

        real = common.read_transcript
        self.addCleanup(setattr, common, "read_transcript", real)
        common.read_transcript = unreadable
        with self.assertRaises(OSError):  # the hook logs this and carries on
            hook.purge_old_records(self.conn, 30)
        self.assertEqual(self._turns(), [("turn-1", 7)])
        common.read_transcript = real
        hook.purge_old_records(self.conn, 30)
        self.assertEqual(total(self.conn, "SUM(turns), SUM(output_tokens)"), (1, 12))

    def test_nothing_is_purged_if_a_subagent_transcript_cannot_be_read(self):
        day = 24 * 3600
        self._write(self._prompt(40 * day + 9),
                    self._reply("m1", 12, 40 * day + 1, stop="end_turn"))
        (self.project / "s" / "subagents" / "agent-x.jsonl").mkdir(parents=True)
        self._old_turn(1, 40 * day, tokens=7)
        with self.assertRaises(OSError):
            hook.purge_old_records(self.conn, 30)
        self.assertEqual(self._turns(), [("turn-1", 7)])

    def test_nothing_can_be_added_between_totalling_and_purging(self):
        self._old_turn(1, 40 * 24 * 3600)
        other = sqlite3.connect(self.tmp / "usage.db", timeout=0)
        self.addCleanup(other.close)
        real = common.save_totals_before_purge
        self.addCleanup(setattr, common, "save_totals_before_purge", real)

        def total_then_write(conn, cutoff):
            real(conn, cutoff)
            with self.assertRaises(sqlite3.OperationalError):
                other.execute("INSERT INTO turns (session_id, turn_id, recorded_at)"
                              " VALUES ('peer', 't', '2000-01-01T00:00:00+00:00')")

        common.save_totals_before_purge = total_then_write
        hook.purge_old_records(self.conn, 30)

    def test_purge_watermark_filters_calls_by_utc_time(self):
        for watermark in ("2026-01-01T09:", "2026-01-01T09:00:00+00:00"):
            with self.subTest(watermark=watermark):
                self.conn.execute("DELETE FROM turns")
                self.conn.execute(
                    "INSERT INTO turns (session_id, turn_id, recorded_at, machine_id)"
                    " VALUES ('s', 'turn-1', '2026-01-01T11:00:00+00:00', ?)", (self.me,))
                common.set_meta(self.conn, common.PURGED_BEFORE_KEY, watermark)
                calls = [
                    common.ApiCall("old", "2026-01-01T10:00:00+02:00", OPUS,
                                   (0, 100, 0, 0), None, False),
                    common.ApiCall("boundary", "2026-01-01T11:00:00+02:00", OPUS,
                                   (0, 5, 0, 0), None, False),
                    common.ApiCall("new", "2026-01-01T07:30:00-02:00", OPUS,
                                   (0, 7, 0, 0), None, False),
                ]
                common.update_session_usage(self.conn, self.me, "s", calls)
                self.assertEqual(self._turns(), [("turn-1", 12)])

    def test_other_sessions_and_machines_are_not_touched(self):
        self._old_turn(1, 500, session="theirs", machine="other")
        for session in ("theirs", "never-recorded"):
            self._write(self._prompt(900), self._reply("m1", 5, 800), session=session)
        self.assertEqual(self._catch_up(), 0)
        self.assertEqual(self._turns(), [("turn-1", 0)])

    def test_every_machine_ends_up_with_the_repaired_turn(self):
        self._old_turn(1, 500, tokens=7)
        self._write(self._prompt(900), self._reply("m1", 5, 800), self._result(790),
                    self._reply("m2", 7, 780, stop="end_turn"))
        mesh.backfill(self.conn, self.me)
        common.catch_up_with_transcripts(
            self.conn, self.me, {}, lambda conn, ids: mesh.emit_turns(conn, ids, late=True))
        events = [json.loads(p) for (p,) in self.conn.execute(
            "SELECT payload FROM oplog ORDER BY lamport")]
        self.assertEqual([e["output_tokens"] for e in events], [7, 12])
        for name, order in (("a", events), ("b", events[::-1])):
            with mesh._db(new_db(self.tmp / f"{name}.db")) as peer:
                for event in order:
                    mesh._project_turn(peer, event)
                self.assertEqual(peer.execute("SELECT output_tokens FROM turns").fetchall(), [(12,)])


if __name__ == "__main__":
    unittest.main()
