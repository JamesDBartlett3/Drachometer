#!/usr/bin/env python3
"""Tests for machine identity, hourly totals, and the mesh version handshake."""

import json
import sqlite3
import sys
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mesh  # noqa: E402
from test_mesh import common, hook, mesh  # noqa: E402

MESH_ID = "m-abcd1234"


def hours_ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def new_db(path: Path) -> Path:
    with mesh._db(path) as conn:
        common.ensure_base_schema(conn)
        mesh.ensure_schema(conn)
    return path


def add_turn(conn, machine: str | None, session: str, number: int = 1, at: str | None = None,
             tools: str | None = '{"Bash":1}', tokens: int = 10, **extra) -> dict:
    row = {"session_id": session, "turn_id": f"turn-{number}", "recorded_at": at or hours_ago(0),
           "stop_reason": "end_turn", "input_tokens": tokens, "output_tokens": 1,
           "cache_read_tokens": 0, "cache_creation_tokens": 0, "cwd": "/w", "git_branch": "main",
           "machine_id": machine, "tool_counts": tools, "session_start": int(number == 1), **extra}
    conn.execute(f"INSERT INTO turns ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                 tuple(row.values()))
    return row


def total(conn, columns: str = "SUM(turns), SUM(input_tokens)", machine: str | None = None):
    where, params = ("WHERE machine_id = ?", (machine,)) if machine else ("", ())
    return conn.execute(f"SELECT {columns} FROM usage_hourly {where}", params).fetchone()


class MachineIdentityTest(test_mesh.MeshTestBase):
    def _fingerprint(self, value):
        self.addCleanup(setattr, common, "_os_fingerprint", common._os_fingerprint)
        common._os_fingerprint = lambda: value

    def test_created_once_and_named(self):
        first = common.machine_identity()
        self.assertEqual(len(first["machine_id"]), 32)
        self.assertTrue(first["name"])
        self.assertEqual(common.machine_identity(), first)

    def test_existing_mesh_node_keeps_its_id(self):
        common.MESH_CONFIG_PATH.write_text('{"node_id": "node-from-0.0.5"}', encoding="utf-8")
        self.assertEqual(common.machine_identity()["machine_id"], "node-from-0.0.5")

    def test_copied_profile_gets_its_own_id(self):
        self._fingerprint("computer-1")
        original = common.machine_identity()["machine_id"]
        self._fingerprint("computer-2")
        copied = common.machine_identity()["machine_id"]
        self.assertNotEqual(copied, original)
        self.assertEqual(common.machine_identity()["machine_id"], copied)

    def test_unknown_fingerprint_changes_nothing(self):
        self._fingerprint("computer-1")
        original = common.machine_identity()["machine_id"]
        self._fingerprint(None)
        self.assertEqual(common.machine_identity()["machine_id"], original)
        self._fingerprint("computer-1")
        self.assertEqual(common.machine_identity()["machine_id"], original)

    def test_damaged_file_is_replaced(self):
        common.MACHINE_PATH.write_text("{oops", encoding="utf-8")
        machine_id = common.machine_identity()["machine_id"]
        self.assertEqual(common.machine_identity()["machine_id"], machine_id)

    def test_simultaneous_first_runs_agree(self):
        barrier, ids = threading.Barrier(8), []

        def run():
            barrier.wait()
            ids.append(common.machine_identity()["machine_id"])

        threads = [threading.Thread(target=run) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(ids), 8)
        self.assertEqual(len(set(ids)), 1)


class MigrationTest(test_mesh.MeshTestBase):
    """A database written by 0.0.5: no machine ids, and events in the old format."""

    def setUp(self):
        super().setUp()
        common.MESH_CONFIG_PATH.write_text('{"node_id": "me"}', encoding="utf-8")
        self.db = new_db(self.tmp / "old.db")
        with mesh._db(self.db) as conn:
            for machine, session in (("me", "mine"), ("other", "theirs"), (None, "unsynced")):
                row = add_turn(conn, None, session, 4, hours_ago(2), tools=None, session_start=None)
                first = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                add_turn(conn, None, session, 7, hours_ago(1), tools=None, session_start=None)
                # Numbers as 0.0.5 wrote them: they grow with every tool result,
                # so a turn's calls have lower ones, and a call right after a
                # Stop repeats that turn's number and was attached to it. The
                # Edit ran after the last Stop.
                for number, hours, tool, linked in (
                        (1, 2.2, "Bash", None), (2, 2.1, "Bash", None), (4, 1.9, "Read", first),
                        (5, 1.8, "Bash", first), (9, 0.5, "Edit", None)):
                    conn.execute(
                        "INSERT INTO tool_calls (session_id, turn_id, recorded_at, tool_name,"
                        " tool_input, turn_pk) VALUES (?, ?, ?, ?, 'secret', ?)",
                        (session, f"turn-{number}", hours_ago(hours), tool, linked))
                if machine:
                    old = {k: v for k, v in mesh.turn_payload(row).items()
                           if k not in ("machine_id", "tool_counts", "session_start")}
                    mesh.emit_event(conn, machine, "turn", old)
                    mesh.emit_event(conn, machine, "tool_call", {"tool_input": "secret"})

    def test_rows_get_an_owner_and_tool_counts(self):
        with mesh._db(self.db) as conn:
            common.prepare_database(conn)
            rows = conn.execute("SELECT session_id, turn_id, machine_id, tool_counts FROM turns "
                                "ORDER BY session_id, turn_id").fetchall()
        first, second = '{"Bash":2}', '{"Bash":1,"Read":1}'
        self.assertEqual(rows, [
            ("mine", "turn-4", "me", first), ("mine", "turn-7", "me", second),
            # turn-7 has no event of its own; its session tells where it ran.
            ("theirs", "turn-4", "other", first), ("theirs", "turn-7", "other", second),
            ("unsynced", "turn-4", "me", first), ("unsynced", "turn-7", "me", second)])

    def test_totals_cover_only_this_machines_history(self):
        with mesh._db(self.db) as conn:
            common.prepare_database(conn)
            self.assertEqual(total(conn), (4, 40))
            self.assertIsNone(total(conn, machine="other")[0])
            self.assertEqual(total(conn, "SUM(session_starts)"), (2,))

    def test_old_events_are_replaced(self):
        with mesh._db(self.db) as conn:
            common.prepare_database(conn)
            self.assertEqual(mesh.upgrade_oplog(conn, "me"), 6)
            events = conn.execute("SELECT entity, origin_node, payload FROM oplog").fetchall()
            self.assertEqual({e[0] for e in events}, {"turn"})
            self.assertEqual(sorted(e[1] for e in events), ["me"] * 4 + ["other"] * 2)
            self.assertNotIn("secret", str(events))
            self.assertEqual(mesh.upgrade_oplog(conn, "me"), 0)

    def test_preparing_twice_changes_nothing(self):
        with mesh._db(self.db) as conn:
            common.prepare_database(conn)
            before = conn.total_changes
            common.prepare_database(conn)
            self.assertEqual(conn.total_changes, before)


class HourlyTotalsTest(test_mesh.MeshTestBase):
    def setUp(self):
        super().setUp()
        self.conn = mesh.connect(new_db(self.tmp / "totals.db"))
        self.addCleanup(self.conn.close)
        self.me = common.prepare_database(self.conn)["machine_id"]

    def _stop(self, session="s", number=1, tokens=10, **kwargs):
        hook.handle_stop(self.conn, {"session_id": session, "turn_id": f"turn-{number}",
                                     "model": "claude-opus-4-8",
                                     "usage": {"input_tokens": tokens}}, self.me, **kwargs)

    def _tool(self, name, session="s", number=1):
        hook.handle_post_tool_use(self.conn, {
            "session_id": session, "turn_id": f"turn-{number}", "tool_name": name,
            "tool_input": {"command": "secret"}})

    def test_stop_records_machine_tools_and_totals(self):
        self._tool("Bash")
        self._tool("Bash")
        self._tool("Read")
        self._stop()
        self.assertEqual(
            self.conn.execute("SELECT machine_id, tool_counts FROM turns").fetchall(),
            [(self.me, '{"Bash":2,"Read":1}')])
        self.assertEqual(
            total(self.conn, "machine_id, turns, session_starts, input_tokens, tool_counts, model_key"),
            (self.me, 1, 1, 10, '{"Bash":2,"Read":1}', "claude-opus-4-8"))

    def test_calls_count_toward_the_stop_that_follows_them(self):
        # The numbers as they really arrive: each tool result adds one, and the
        # first call of a turn can repeat the number of the turn before.
        self._tool("Bash", number=1)
        self._tool("Bash", number=2)
        self._stop(number=3)
        self._tool("Read", number=3)
        self._tool("Edit", number=5)
        self._stop(number=6)
        self.assertEqual(
            self.conn.execute("SELECT turn_id, tool_counts FROM turns ORDER BY id").fetchall(),
            [("turn-3", '{"Bash":2}'), ("turn-6", '{"Edit":1,"Read":1}')])

    def test_calls_of_an_interrupted_turn_count_toward_the_next(self):
        self._stop(number=1)
        self._tool("Bash", number=2)  # interrupted: no Stop for turn-2
        self._tool("Read", number=3)
        self._stop(number=3)
        self.assertEqual(
            self.conn.execute("SELECT turn_id, tool_counts FROM turns ORDER BY id").fetchall(),
            [("turn-1", "{}"), ("turn-3", '{"Bash":1,"Read":1}')])

    def test_repeated_stop_moves_the_turn_between_hours(self):
        self._stop(tokens=10)
        earlier = hours_ago(3)
        self.conn.execute("UPDATE turns SET recorded_at = ?", (earlier,))
        self.conn.execute("UPDATE usage_hourly SET hour = ?", (common.hour_of(earlier),))
        self._stop(tokens=25)
        self.assertEqual(total(self.conn), (1, 25))

    def test_replicated_event_has_counts_but_no_tool_input(self):
        self._tool("Bash")
        self._stop(replicate=True)
        rows = self.conn.execute("SELECT origin_node, entity, payload FROM oplog").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:2], (self.me, "turn"))
        self.assertEqual(json.loads(rows[0][2])["tool_counts"], '{"Bash":1}')
        self.assertNotIn("secret", rows[0][2])

    def test_purge_keeps_totals_and_whole_hours(self):
        cutoff_hour = common.hour_of(hours_ago(30 * 24))
        add_turn(self.conn, self.me, "in-cutoff-hour", at=f"{cutoff_hour}:00:00.000001+00:00")
        add_turn(self.conn, self.me, "old", at=hours_ago(40 * 24), tokens=7)
        add_turn(self.conn, self.me, "new", tokens=5)
        hook.purge_old_records(self.conn, 30)
        self.assertEqual(
            [r[0] for r in self.conn.execute("SELECT session_id FROM turns ORDER BY id")],
            ["in-cutoff-hour", "new"])
        self.assertEqual(total(self.conn), (1, 7))  # "new" is counted by its own Stop
        hook.purge_old_records(self.conn, 30)
        self.assertEqual(total(self.conn), (1, 7))

    def test_nothing_is_purged_if_totals_cannot_be_saved(self):
        add_turn(self.conn, self.me, "old", at=hours_ago(40 * 24))
        self.conn.execute("DROP TABLE usage_hourly")
        with self.assertRaises(sqlite3.OperationalError):
            hook.purge_old_records(self.conn, 30)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)

    def test_detail_that_counted_less_does_not_replace_a_total(self):
        add_turn(self.conn, self.me, "s", at="2026-01-01T09:00:00+00:00", output_tokens=100)
        common.refresh_hourly_totals(self.conn, self.me)
        self.conn.execute("UPDATE turns SET output_tokens = 10")
        self.assertEqual(common.refresh_hourly_totals(self.conn, self.me), 0)

    def test_an_older_copy_does_not_lower_a_total(self):
        row = [self.me, "2026-01-01T09", "", "", "", 1, 1, 0, 100, 0, 0, "{}", 2]
        common.store_totals_row(self.conn, tuple(row))
        older = tuple(row[:8] + [7] + row[9:12] + [1])
        common.merge_own_totals(self.conn, self.me, [older], from_peer=False)
        self.assertEqual(total(self.conn, "output_tokens"), (100,))

    def test_a_name_taken_back_beats_a_late_record_of_the_one_between(self):
        for name, day in (("A", 1), ("A", 3), ("B", 2)):
            common.record_machine_name(self.conn, "m", name, f"2026-01-0{day}T00:00:00+00:00")
        self.assertEqual(self.conn.execute(
            "SELECT name FROM machines WHERE machine_id = 'm'").fetchone(), ("A",))

    def test_recounting_never_lowers_a_total(self):
        at = hours_ago(5)
        for i in range(3):
            add_turn(self.conn, self.me, f"s{i}", at=at)
        common.refresh_hourly_totals(self.conn, self.me)
        self.conn.execute("DELETE FROM turns WHERE session_id <> 's0'")
        self.assertEqual(common.refresh_hourly_totals(self.conn, self.me), 0)
        self.assertEqual(total(self.conn), (3, 30))

    def test_a_session_spanning_a_purge_counts_once(self):
        # A first turn's number is rarely 1, so it says nothing about the start.
        self._stop(session="s", number=17)
        self.conn.execute("UPDATE turns SET recorded_at = ?", (hours_ago(40 * 24),))
        self.conn.execute("DELETE FROM usage_hourly")
        self._stop(session="s", number=30)
        hook.purge_old_records(self.conn, 30)
        self._stop(session="s", number=41)
        self._stop(session="new", number=12)
        self.assertEqual(total(self.conn, "SUM(turns), SUM(session_starts)"), (4, 2))
        self.assertEqual(common.refresh_hourly_totals(self.conn, self.me), 0)

    def test_other_machines_history_survives_a_purge_here(self):
        at = hours_ago(40 * 24)
        add_turn(self.conn, "other", "theirs", at=at, tokens=8)
        hook.purge_old_records(self.conn, 30)
        self.assertEqual(total(self.conn, "turns, input_tokens, rev", "other"), (1, 8, 0))
        # The owner's own row, whatever its revision, replaces the stand-in.
        row = ("other", common.hour_of(at), "", "/w", "main", 2, 1, 16, 2, 0, 0, "{}", 1)
        self.assertTrue(common.store_totals_row(self.conn, row))
        self.assertEqual(total(self.conn, machine="other"), (2, 16))

    def test_synthetic_sessions_are_not_counted(self):
        add_turn(self.conn, self.me, "__install_test__")
        self.assertEqual(common.refresh_hourly_totals(self.conn, self.me), 0)

    def _row(self, hour, turns, rev):
        return (self.me, hour, "", "", "", turns, 0, 0, 0, 0, 0, "{}", rev)

    def _merged(self, held, theirs, from_peer):
        self.conn.execute("DELETE FROM usage_hourly")
        for row in held:
            common.store_totals_row(self.conn, row)
        common.merge_own_totals(self.conn, self.me, theirs, from_peer)
        return {hour: (turns, rev) for hour, turns, rev in self.conn.execute(
            "SELECT hour, turns, rev FROM usage_hourly")}

    def test_merging_own_totals_republishes_what_peers_lack(self):
        a, b, c = "2026-01-01T00", "2026-01-01T01", "2026-01-01T02"
        # After a reset: b and c were counted again locally from revision 1.
        merged = self._merged([self._row(b, 9, 1), self._row(c, 4, 2)],
                              [self._row(a, 5, 70), self._row(b, 3, 80)], from_peer=True)
        self.assertEqual(merged[a], (5, 70))  # the peer has this one already
        self.assertEqual({merged[b][0], merged[c][0]}, {9, 4})
        self.assertGreater(min(merged[b][1], merged[c][1]), 80)

    def test_merging_an_old_backup_republishes_what_it_adds(self):
        a, b = "2026-01-01T00", "2026-01-01T01"
        merged = self._merged([self._row(b, 9, 500)],
                              [self._row(a, 5, 3), self._row(b, 2, 4)], from_peer=False)
        self.assertEqual(merged[b], (9, 500))
        self.assertEqual(merged[a][0], 5)
        self.assertGreater(merged[a][1], 500)


class NodesTestCase(test_mesh.MeshTestBase):
    """Real nodes on loopback, all driven from this process."""

    def _cfg(self, node: str) -> dict:
        return {"enabled": True, "mesh_id": MESH_ID, "node_id": node, "peers": [],
                "max_retries": 0}

    def _node(self, node: str, version: str = "test") -> tuple[Path, str]:
        db = new_db(self.tmp / f"{node}.db")
        cfg = self._cfg(node)
        registry = mesh._PeerRegistry(cfg)
        server = mesh._ThreadingHTTPServer(
            ("127.0.0.1", 0), mesh._make_mesh_handler(cfg, registry, version, db))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02},
                         daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.registries = {**getattr(self, "registries", {}), node: registry}
        return db, f"127.0.0.1:{server.server_address[1]}"

    def _record(self, db: Path, node: str, session: str, **kwargs) -> None:
        with mesh._db(db) as conn:
            add_turn(conn, node, session, **kwargs)
            mesh.backfill(conn, node)
            common.refresh_hourly_totals(conn, node)

    def _pull(self, db: Path, node: str, peer: str) -> int:
        mesh.DB_PATH = db
        return mesh.sync_with_peer(self._cfg(node), peer)

    def _totals(self, db: Path) -> dict:
        with mesh._db(db) as conn:
            return dict(conn.execute(
                "SELECT machine_id, SUM(turns) FROM usage_hourly GROUP BY machine_id"))


class TotalsReplicationTest(NodesTestCase):
    def test_totals_and_names_travel_through_a_third_node(self):
        a, peer_a = self._node("nodeA")
        b, peer_b = self._node("nodeB")
        c, _ = self._node("nodeC")
        self._record(a, "nodeA", "a1", at=hours_ago(40 * 24))
        with mesh._db(a) as conn:
            common.record_machine_name(conn, "nodeA", "laptop")
            hook.purge_old_records(conn, 30)
        self._pull(b, "nodeB", peer_a)
        self._pull(c, "nodeC", peer_b)  # C never talks to A
        self.assertEqual(self._totals(c), {"nodeA": 1})
        with mesh._db(c) as conn:
            self.assertEqual(conn.execute("SELECT machine_id, name FROM machines").fetchall(),
                             [("nodeA", "laptop")])

    def test_only_changed_totals_are_fetched(self):
        a, peer_a = self._node("nodeA")
        b, _ = self._node("nodeB")
        self.addCleanup(setattr, mesh, "TOTALS_BATCH", mesh.TOTALS_BATCH)
        mesh.TOTALS_BATCH = 2
        for i in range(5):
            self._record(a, "nodeA", f"s{i}", at=hours_ago(10 + i))
        requested = []
        orig = mesh._get_json
        self.addCleanup(setattr, mesh, "_get_json", orig)
        mesh._get_json = lambda peer, path, timeout=5.0: (
            requested.append(path) or orig(peer, path, timeout))

        def requests() -> int:
            count = sum("/mesh/totals" in path for path in requested)
            requested.clear()
            return count

        self._pull(b, "nodeB", peer_a)
        self.assertEqual(self._totals(b), {"nodeA": 5})
        self.assertEqual(requests(), 3)  # 5 rows, 2 per page
        self._pull(b, "nodeB", peer_a)
        self.assertEqual(requests(), 0)
        self._record(a, "nodeA", "later", at=hours_ago(1))
        self._pull(b, "nodeB", peer_a)
        self.assertEqual((requests(), self._totals(b)), (1, {"nodeA": 6}))

    def test_a_reset_machine_gets_its_history_back(self):
        a, peer_a = self._node("nodeA")
        b, peer_b = self._node("nodeB")
        for i in range(4):
            self._record(a, "nodeA", f"old{i}", at=hours_ago(100 + i))
        self._pull(b, "nodeB", peer_a)
        with mesh._db(a) as conn:  # the user deleted the database and carried on
            for table in ("turns", "oplog", "usage_hourly"):
                conn.execute(f"DELETE FROM {table}")
        self._record(a, "nodeA", "new", at=hours_ago(1))
        self._pull(a, "nodeA", peer_b)
        self.assertEqual(self._totals(a), {"nodeA": 5})
        self._pull(b, "nodeB", peer_a)
        self.assertEqual(self._totals(b), {"nodeA": 5})

    def test_malformed_totals_are_ignored(self):
        db, _ = self._node("nodeB")
        good = ["nodeA", "2026-01-01T00", "", "", "", 1, 1, 2, 3, 4, 5, '{"Bash":1}', 7]

        def broken(index, value):
            return [*good[:index], value, *good[index + 1:]]

        bad = [broken(0, "someone-else"), broken(1, "yesterday"), broken(2, None),
               broken(5, "1"), broken(5, -1), broken(5, True), broken(12, None), good[:5], "row"]
        with mesh._db(db) as conn:
            mesh._store_totals(conn, "nodeA", bad, None)
            self.assertIsNone(total(conn)[0])
            mesh._store_totals(conn, "nodeA", [good], None)
            self.assertEqual(total(conn), (1, 2))

    def test_events_must_come_from_the_machine_they_describe(self):
        db, _ = self._node("nodeB")

        def event(origin, entity="turn"):
            payload = mesh.turn_payload({"session_id": "s", "turn_id": "turn-1",
                                         "recorded_at": hours_ago(1), "machine_id": "nodeA"})
            return {"event_id": mesh.event_id_for(entity, mesh._canonical(payload)),
                    "origin_node": origin, "lamport": 1, "created_at": payload["recorded_at"],
                    "entity": entity, "payload": payload}

        with mesh._db(db) as conn:
            self.assertFalse(mesh.apply_event(conn, event("nodeX")))
            self.assertFalse(mesh.apply_event(conn, event("nodeA", "tool_call")))
            self.assertTrue(mesh.apply_event(conn, event("nodeA")))

    def test_import_from_each_kind_of_database(self):
        # Never upgraded: rows belong to the label.
        old = self.tmp / "old.db"
        test_mesh.seed_db(old, "ignored", ["x1"])
        with mesh._db(old) as conn:
            conn.executescript("DROP TABLE oplog; UPDATE turns SET machine_id = NULL;")
        # Current, with history that only survives as totals.
        current = new_db(self.tmp / "current.db")
        with mesh._db(current) as conn:
            common.set_meta(conn, common.LOCAL_MACHINE_KEY, "desk")
            common.record_machine_name(conn, "desk", "Desk PC")
            add_turn(conn, "desk", "gone", at=hours_ago(40 * 24))
            hook.purge_old_records(conn, 30)
            add_turn(conn, "desk", "kept")
        target = new_db(self.tmp / "target.db")
        with mesh._db(target) as conn:
            for path, label in ((old, "bob"), (current, None), (current, None)):
                mesh.import_database(conn, path, label)
            self.assertEqual(
                conn.execute("SELECT session_id, machine_id, tool_counts FROM turns "
                             "ORDER BY session_id").fetchall(),
                [("kept", "desk", '{"Bash":1}'), ("x1", "bob", '{"Bash":1}')])
            self.assertEqual(total(conn, machine="desk"), (1, 10))
            self.assertIn(("Desk PC",), conn.execute("SELECT name FROM machines").fetchall())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0], 1)


class VersionHandshakeTest(NodesTestCase):
    def _raw(self, peer: str, path: str, version: str | None, body: dict | None = None) -> int:
        """Status of a request as sent by a node running ``version``."""
        headers = {mesh.VERSION_HEADER: version} if version is not None else {}
        data = json.dumps({"mesh_id": MESH_ID, **body}).encode() if body is not None else None
        url = f"http://{peer}{mesh._mesh_path(path, MESH_ID)}"
        try:
            with urllib.request.urlopen(
                    urllib.request.Request(url, data=data, headers=headers), timeout=5) as resp:
                return resp.status
        except urllib.error.HTTPError as exc:
            exc.close()
            return exc.code

    def _peers(self) -> list[tuple]:
        warning = mesh.version_warning() or {"peers": []}
        return [(p["name"] or p["node_id"], p["version"], p["needs_update"])
                for p in warning["peers"]]

    def test_every_data_endpoint_needs_the_same_version(self):
        _, peer = self._node("nodeA")
        calls = [("/mesh/digest", None), ("/mesh/event-ids", None), ("/mesh/totals", None),
                 ("/mesh/events", {"ids": []}), ("/mesh/announce", {"node_id": "nodeB"})]
        for path, body in calls:
            for version, status in (("test", 200), ("0.0.5", 426), ("", 426), (None, 426)):
                with self.subTest(path=path, version=version):
                    self.assertEqual(self._raw(peer, path, version, body), status)
        self.assertEqual(self._raw(peer, "/mesh/hello", None), 200)  # how versions are compared

    def test_a_node_without_a_version_of_its_own_syncs_with_nobody(self):
        _, peer = self._node("nodeA", version="")
        self.assertEqual(self._raw(peer, "/mesh/digest", "", None), 426)

    def test_other_versions_are_refused_and_named_until_updated(self):
        a, _ = self._node("nodeA")
        old_db, old_peer = self._node("nodeB", version="0.0.9")
        mesh._RUNTIME["app_version"] = "0.0.10"  # sorts before 0.0.9 as text
        self._record(old_db, "nodeB", "b1")
        self.assertEqual(self._pull(a, "nodeA", old_peer), 0)
        self.assertEqual(test_mesh.turn_sessions(a), set())
        self.assertEqual(self._totals(a), {})
        warning = mesh.version_warning()
        self.assertEqual([(p["version"], p["needs_update"]) for p in warning["peers"]],
                         [("0.0.9", True)])
        self.assertFalse(warning["this_machine"]["needs_update"])

        db, peer = self._node("nodeB", version="0.0.10")  # updated, at a new address
        self.assertEqual(self._pull(a, "nodeA", peer), 1)
        self.assertIsNone(mesh.version_warning())

    def test_this_machine_can_be_the_outdated_one(self):
        a, _ = self._node("nodeA")
        mesh._RUNTIME["app_version"] = "1.2.0"
        for node, version in (("nodeB", "1.3.0"), ("nodeC", "1.1.0")):
            self._pull(a, "nodeA", self._node(node, version=version)[1])
        warning = mesh.version_warning()
        self.assertEqual(warning["newest_version"], "1.3.0")
        self.assertTrue(warning["this_machine"]["needs_update"])
        self.assertEqual({p["version"]: p["needs_update"] for p in warning["peers"]},
                         {"1.3.0": False, "1.1.0": True})

    def test_silent_peers_are_incompatible(self):
        a, _ = self._node("nodeA")
        answers = {}
        self.addCleanup(setattr, mesh, "_get_json", mesh._get_json)
        mesh._get_json = lambda peer, path, timeout=5.0: answers["hello"]
        current = {"ok": True, "node_id": "nodeB", "schema_version": mesh.SCHEMA_VERSION}
        for label, hello in (
            ("no version", current),
            ("empty version", {**current, "app_version": ""}),
            ("0.0.1, which only names its mesh",
             {"mesh_id": MESH_ID, "node_id": "nodeB", "schema_version": 1}),
            ("same release number, older protocol",
             {**current, "app_version": "test", "schema_version": 1}),
        ):
            with self.subTest(label):
                mesh._RUNTIME["refused_peers"].clear()
                answers["hello"] = hello
                self.assertEqual(self._pull(a, "nodeA", "10.0.0.9:9874"), 0)
                self.assertEqual([p[2] for p in self._peers()], [True])

    def test_other_meshes_do_not_cause_warnings(self):
        a, _ = self._node("nodeA")
        self.addCleanup(setattr, mesh, "_get_json", mesh._get_json)
        mesh._get_json = lambda peer, path, timeout=5.0: {"ok": False, "mesh_id_match": False}
        self.assertEqual(self._pull(a, "nodeA", "10.0.0.9:9874"), 0)
        self.assertIsNone(mesh.version_warning())

    def test_heartbeat_from_an_old_node_is_enough_for_a_warning(self):
        _, peer = self._node("nodeA")
        mesh._RUNTIME["app_version"] = "0.0.6"
        # Exactly what 0.0.5 sends.
        body = {"node_id": "nodeB", "advertise": "10.0.0.9:9874"}
        self.assertEqual(self._raw(peer, "/mesh/announce", None, body), 426)
        self.assertEqual(self._peers(), [("nodeB", None, True)])
        self.assertEqual(self.registries["nodeA"].all(), [])
        # Asked directly it does say 0.0.5; the next heartbeat must not undo that.
        mesh._refuse_peer("version", "10.0.0.9:9874", {"node_id": "nodeB", "app_version": "0.0.5"})
        self._raw(peer, "/mesh/announce", None, body)
        self.assertEqual(self._peers(), [("nodeB", "0.0.5", True)])

    def test_warning_expires_when_the_peer_is_gone(self):
        mesh._refuse_peer("version", "10.0.0.9:9874", {"node_id": "nodeB"})
        self.assertIsNotNone(mesh.version_warning())
        mesh._RUNTIME["refused_peers"]["nodeB"]["last_seen"] -= mesh.REFUSED_PEER_TTL + 1
        self.assertIsNone(mesh.version_warning())

    def test_clones_sharing_a_machine_id_are_refused(self):
        a, _ = self._node("nodeA")
        _, clone = self._node("nodeA")
        self._pull(a, "nodeA", clone)  # same computer: just our own address
        self.assertIsNone(mesh.version_warning())
        self.addCleanup(setattr, mesh, "_host_key", mesh._host_key)
        real, calls = mesh._host_key(), []
        mesh._host_key = lambda: calls.append(1) or (real if len(calls) == 1 else "another computer")
        self.assertEqual(self._pull(a, "nodeA", clone), 0)
        self.assertEqual([p["reason"] for p in mesh.version_warning()["peers"]], ["same_machine_id"])

    def test_status_reports_the_warning(self):
        mesh.save_config(self._cfg("nodeA"))
        mesh._refuse_peer("version", "10.0.0.9:9874", {"node_id": "nodeB", "name": "laptop"})
        status = mesh.runtime_status()
        self.assertEqual(status["app_version"], "test")
        self.assertEqual(status["version_warning"]["peers"][0]["name"], "laptop")

    def test_an_unreachable_peer_counts_as_a_failure(self):
        a, _ = self._node("nodeA")
        port, reserved = self._reserve_port()
        reserved.close()
        mesh.DB_PATH = a
        cfg = {**self._cfg("nodeA"), "peers": [f"127.0.0.1:{port}"]}
        self.addCleanup(mesh._RUNTIME.update, peer_fail_counts={}, last_sync_ok=None)
        mesh.sync_round(cfg, mesh._PeerRegistry(cfg))
        self.assertFalse(mesh._RUNTIME["last_sync_ok"])
        self.assertEqual(mesh._RUNTIME["peer_fail_counts"], {f"127.0.0.1:{port}": 1})


if __name__ == "__main__":
    unittest.main()
