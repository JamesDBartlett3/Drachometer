#!/usr/bin/env python3
"""Tests for drachometer mesh replication (phase 1).

Stdlib unittest only -- no third-party dependencies, matching the project.
Run with:  python -m unittest discover -s tests
"""

import importlib.util
import json
import os
import sqlite3
import ipaddress
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import drachometer_common as common  # noqa: E402
import drachometer_mesh as mesh  # noqa: E402

# The hook file uses dashes in its name, so it cannot be imported normally.
_HOOK_SPEC = importlib.util.spec_from_file_location(
    "drachometer_log_usage",
    Path(__file__).resolve().parent.parent / "hooks" / "drachometer-log-usage.py",
)
hook = importlib.util.module_from_spec(_HOOK_SPEC)
_HOOK_SPEC.loader.exec_module(hook)

# Minimal slice of the production schema sufficient to exercise replication.
BASE_SCHEMA = """
CREATE TABLE models (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_key TEXT NOT NULL UNIQUE,
    model_name TEXT, model_version TEXT, model_provider TEXT,
    input_price_per_mtok REAL, output_price_per_mtok REAL,
    cache_read_price_per_mtok REAL, cache_creation_price_per_mtok REAL
);
CREATE TABLE turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL, turn_id TEXT NOT NULL, recorded_at TEXT NOT NULL,
    stop_reason TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0, cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    cwd TEXT, git_branch TEXT, model TEXT,
    model_id INTEGER REFERENCES models(id),
    UNIQUE(session_id, turn_id)
);
CREATE TABLE tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_pk INTEGER REFERENCES turns(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL, turn_id TEXT NOT NULL, recorded_at TEXT NOT NULL,
    tool_name TEXT, tool_input TEXT, exit_code INTEGER, error TEXT
);
"""


_real_connect = mesh.connect


def connect_without_fsync(db_path=None):
    """Surviving a power cut is not under test, and waiting for the disk is
    most of what these tests would otherwise do."""
    conn = _real_connect(db_path)
    conn.execute("PRAGMA synchronous=OFF")
    return conn


def seed_db(path: Path, node_id: str, sessions, model_key="claude-opus-4-8"):
    """Create a schema-complete DB, insert one turn per session, emit events."""
    conn = connect_without_fsync(path)
    conn.executescript(BASE_SCHEMA)
    mesh.ensure_schema(conn)
    mid = mesh.ensure_model_row(conn, model_key)
    for i, sess in enumerate(sessions):
        recorded = f"2026-06-26T10:0{i}:00+00:00"
        conn.execute(
            """INSERT INTO turns (session_id, turn_id, recorded_at, stop_reason,
                   input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                   cwd, git_branch, model, model_id)
               VALUES (?, 'turn-1', ?, 'end_turn', 100, 50, 0, 0, '/tmp', 'main', ?, ?)""",
            (sess, recorded, model_key, mid),
        )
        conn.execute(
            """INSERT INTO tool_calls (uid, turn_pk, session_id, turn_id, recorded_at,
                   tool_name, tool_input, exit_code, error)
               VALUES (?, NULL, ?, 'turn-1', ?, 'Bash', '{}', 0, NULL)""",
            (f"{node_id}-tc-{i}", sess, recorded),
        )
    conn.commit()
    mesh.backfill(conn, node_id)
    conn.close()


def turn_sessions(path: Path):
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT session_id FROM turns")}
    finally:
        conn.close()


def event_count(path: Path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0]
    finally:
        conn.close()


class MeshTestBase(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: on Windows a mesh server's daemon thread or a
        # lingering WAL handle can briefly hold a DB file past server shutdown.
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name)
        # Registered first -> runs last (LIFO), after any server shutdown a test
        # adds, so the DB files are unlocked before the temp dir is removed.
        self.addCleanup(self._tmp.cleanup)
        # Redirect module globals so nothing touches the real ~/.claude.
        self.addCleanup(setattr, mesh, "connect", mesh.connect)
        mesh.connect = connect_without_fsync
        self._orig = (mesh.DB_PATH, mesh.CONFIG_PATH, mesh.LOG_PATH)
        self.addCleanup(self._restore_globals)
        mesh.DB_PATH = self.tmp / "drachometer.db"
        mesh.CONFIG_PATH = self.tmp / "mesh.json"
        mesh.LOG_PATH = self.tmp / "mesh.log"
        for name, value in (("MACHINE_PATH", self.tmp / "machine.json"),
                            ("MESH_CONFIG_PATH", self.tmp / "mesh.json")):
            self.addCleanup(setattr, common, name, getattr(common, name))
            setattr(common, name, value)
        self.addCleanup(mesh._RUNTIME.update, app_version=mesh._RUNTIME["app_version"],
                        refused_peers={})
        mesh._RUNTIME.update(app_version="test", refused_peers={})

    def _restore_globals(self):
        mesh.DB_PATH, mesh.CONFIG_PATH, mesh.LOG_PATH = self._orig

    def _reserve_port(self) -> tuple[int, socket.socket]:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        self.addCleanup(sock.close)
        return sock.getsockname()[1], sock

    def _mesh_server_script(self, db_path: Path, config_path: Path, log_path: Path) -> str:
        repo_root = Path(__file__).resolve().parent.parent
        return (
            "import os\n"
            "import sys\n"
            "import time\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(repo_root)!r})\n"
            "import drachometer_mesh as mesh\n"
            f"mesh.common.MACHINE_PATH = Path({str(config_path) + '.machine'!r})\n"
            f"mesh.common.MESH_CONFIG_PATH = Path({str(config_path)!r})\n"
            f"mesh.DB_PATH = Path({str(db_path)!r})\n"
            f"mesh.CONFIG_PATH = Path({str(config_path)!r})\n"
            f"mesh.LOG_PATH = Path({str(log_path)!r})\n"
            "mesh.ensure_schema(mesh.connect(mesh.DB_PATH))\n"
            "if os.environ.get('MESH_LISTEN_FD'):\n"
            "    mesh.start_mesh(app_version='test', db_path=mesh.DB_PATH, inherited_socket=int(os.environ['MESH_LISTEN_FD']))\n"
            "else:\n"
            "    mesh.start_mesh(app_version='test', db_path=mesh.DB_PATH)\n"
            "while True:\n"
            "    time.sleep(1)\n"
        )

    def _spawn_mesh_node(self, db_path: Path, node_id: str, mesh_id: str, port: int, listen_socket: socket.socket | None = None) -> subprocess.Popen:
        config_path = self.tmp / f"{node_id}-mesh.json"
        log_path = self.tmp / f"{node_id}-mesh.log"
        cfg = {
            "enabled": True,
            "mesh_id": mesh_id,
            "node_id": node_id,
            "schema_version": mesh.SCHEMA_VERSION,
            "listen_host": "127.0.0.1",
            "listen_port": port,
            "advertise_host": "127.0.0.1",
            "advertise_port": port,
            "peers": [],
            "sync_interval_seconds": 1,
            "log_level": "info",
            "max_retries": 1,
            "retry_backoff_seconds": 0.1,
            "retention_days": 0,
            "retention_keep_per_origin": 50,
            "compress_payloads": False,
        }
        mesh.CONFIG_PATH = config_path
        mesh.save_config(cfg)
        mesh.LOG_PATH = log_path
        env = os.environ.copy()
        pass_fds = []
        if listen_socket is not None:
            if os.name != 'nt':
                fd = listen_socket.fileno()
                os.set_inheritable(fd, True)
                pass_fds.append(fd)
                env["MESH_LISTEN_FD"] = str(fd)
            else:
                # Windows socket handles aren't CRT file descriptors, so
                # os.set_inheritable()/pass_fds can't hand them to a child
                # process. Release the reservation and let the child bind
                # the (now free) port itself.
                listen_socket.close()

        kwargs = {}
        if os.name != 'nt':
            kwargs['pass_fds'] = pass_fds

        proc = subprocess.Popen(
            [sys.executable, "-c", self._mesh_server_script(db_path, config_path, log_path)],
            cwd=str(Path(__file__).resolve().parent.parent),
            start_new_session=True if os.name != 'nt' else False,
            env=env,
            **kwargs
        )
        self.addCleanup(self._terminate_process, proc)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                hello_url = f"http://127.0.0.1:{port}{mesh._mesh_path('/mesh/hello', mesh_id)}"
                with urllib.request.urlopen(hello_url, timeout=0.5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                    if payload.get("ok") and payload.get("node_id") == node_id:
                        return proc
            except Exception:
                time.sleep(0.1)
        self._terminate_process(proc)
        raise RuntimeError(f"mesh node {node_id} failed to start on port {port}")

    def _terminate_process(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


class TestEventIdentity(MeshTestBase):
    def test_emit_is_idempotent_on_identical_content(self):
        db = self.tmp / "a.db"
        seed_db(db, "nodeA", ["s1"])
        conn = sqlite3.connect(db)
        before = conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0]
        # Re-emit the exact same turn content: content hash collides -> no-op.
        mesh.emit_event(conn, "nodeA", "turn", mesh.turn_payload({
            "session_id": "s1", "turn_id": "turn-1",
            "recorded_at": "2026-06-26T10:00:00+00:00", "stop_reason": "end_turn",
            "input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 0,
            "cache_creation_tokens": 0, "cwd": "/tmp", "git_branch": "main",
            "model_key": "claude-opus-4-8", "machine_id": "nodeA",
            "tool_counts": '{"Bash":1}', "session_start": 1,
        }))
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0]
        conn.close()
        self.assertEqual(before, after)

    def test_apply_event_idempotent(self):
        src = self.tmp / "src.db"
        dst = self.tmp / "dst.db"
        seed_db(src, "nodeA", ["s1"])
        conn_dst = sqlite3.connect(dst)
        conn_dst.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn_dst)
        conn_src = sqlite3.connect(src)
        events = [dict(zip(
            ["event_id", "origin_node", "lamport", "created_at", "entity", "op", "payload"], r))
            for r in conn_src.execute(
                "SELECT event_id, origin_node, lamport, created_at, entity, op, payload FROM oplog")]
        conn_src.close()
        first = sum(mesh.apply_event(conn_dst, ev) for ev in events)
        second = sum(mesh.apply_event(conn_dst, ev) for ev in events)
        conn_dst.commit()
        self.assertEqual(first, len(events))
        self.assertEqual(second, 0)  # replay applies nothing
        conn_dst.close()

    def test_lww_does_not_overwrite_newer_turn(self):
        dst = self.tmp / "dst.db"
        conn = sqlite3.connect(dst)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        newer = {"session_id": "s1", "turn_id": "turn-1",
                 "recorded_at": "2026-06-26T12:00:00+00:00", "stop_reason": "end_turn",
                 "input_tokens": 999, "output_tokens": 0, "cache_read_tokens": 0,
                 "cache_creation_tokens": 0, "cwd": None, "git_branch": None,
                 "model_key": "claude-opus-4-8", "machine_id": "n", "tool_counts": "{}"}
        older = dict(newer, recorded_at="2026-06-26T08:00:00+00:00", input_tokens=1)
        mesh.apply_event(conn, {"event_id": mesh.event_id_for("turn", mesh._canonical(newer)),
                                "origin_node": "n", "lamport": 2,
                                "created_at": newer["recorded_at"], "entity": "turn",
                                "op": "upsert", "payload": newer})
        mesh.apply_event(conn, {"event_id": mesh.event_id_for("turn", mesh._canonical(older)),
                                "origin_node": "n", "lamport": 1,
                                "created_at": older["recorded_at"], "entity": "turn",
                                "op": "upsert", "payload": older})
        conn.commit()
        tokens = conn.execute(
            "SELECT input_tokens FROM turns WHERE session_id='s1'").fetchone()[0]
        conn.close()
        self.assertEqual(tokens, 999)  # newer record wins regardless of apply order

    def test_forged_event_id_is_rejected(self):
        # event_id must equal the content hash of the payload; a peer that
        # cannot prove an event's identity must not get it into the oplog.
        dst = self.tmp / "dst.db"
        conn = sqlite3.connect(dst)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        payload = {"session_id": "s1", "turn_id": "turn-1",
                   "recorded_at": "2026-06-26T12:00:00+00:00", "stop_reason": "end_turn",
                   "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
                   "cache_creation_tokens": 0, "cwd": None, "git_branch": None,
                   "model_key": "claude-opus-4-8", "machine_id": "n", "tool_counts": "{}"}
        rejected = mesh.apply_event(conn, {"event_id": "0" * 40, "origin_node": "n",
                                           "lamport": 1, "created_at": payload["recorded_at"],
                                           "entity": "turn", "op": "upsert", "payload": payload})
        conn.commit()
        self.assertFalse(rejected)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        conn.close()

    def test_malformed_events_are_rejected_not_fatal(self):
        dst = self.tmp / "dst.db"
        conn = sqlite3.connect(dst)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        bad_events = [
            {"origin_node": "n", "lamport": 1, "created_at": "2026-06-26T00:00:00+00:00",
             "entity": "turn", "payload": "{}"},                                # no event_id
            {"event_id": "x", "origin_node": "n", "lamport": "not-a-number",
             "created_at": "2026-06-26T00:00:00+00:00", "entity": "turn", "payload": "{}"},
            {"event_id": "x", "origin_node": "", "lamport": 1,
             "created_at": "2026-06-26T00:00:00+00:00", "entity": "turn", "payload": "{}"},
            {"event_id": "x", "origin_node": "n", "lamport": 1,
             "created_at": "2026-06-26T00:00:00+00:00", "entity": "turn", "payload": "not-json"},
            "not-even-a-dict",
        ]
        for ev in bad_events:
            self.assertFalse(mesh.apply_event(conn, ev))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 0)
        conn.close()

    def _turn_event(self, **overrides):
        payload = {"session_id": "s1", "turn_id": "turn-1",
                   "recorded_at": "2026-06-26T12:00:00+00:00", "stop_reason": "end_turn",
                   "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": 0,
                   "cache_creation_tokens": 0, "cwd": None, "git_branch": None,
                   "model_key": "claude-opus-4-8", "machine_id": "n", "tool_counts": "{}"}
        payload.update(overrides)
        return {"event_id": mesh.event_id_for("turn", mesh._canonical(payload)),
                "origin_node": "n", "lamport": 1, "created_at": payload["recorded_at"],
                "entity": "turn", "op": "upsert", "payload": payload}

    def test_hash_valid_event_with_wrong_typed_payload_field_is_rejected(self):
        # A buggy/version-mismatched peer can emit a hash-valid event whose
        # payload types are wrong; it used to raise mid-projection and roll
        # back the whole sync batch, permanently halting replication.
        dst = self.tmp / "dst.db"
        conn = sqlite3.connect(dst)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        for bad in ({"model_key": {"tier": "opus"}}, {"session_id": None},
                    {"input_tokens": {"n": 1}}, {"stop_reason": ["end_turn"]},
                    {"tool_counts": '{"":1}'}, {"tool_counts": "[" * 2000 + "]" * 2000},
                    {"tool_counts": json.dumps({"x" * 257: 1})}):
            with self.subTest(bad=bad):
                self.assertFalse(mesh.apply_event(conn, self._turn_event(**bad)))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        conn.close()

    def test_hash_valid_event_with_non_dict_payload_is_rejected(self):
        # The payload JSON string can decode to any JSON value; a non-dict used
        # to raise AttributeError in the well-typed check (payload.get) and
        # crash-loop the sync batch. Must be rejected like a bad hash.
        dst = self.tmp / "dst.db"
        conn = sqlite3.connect(dst)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        for decoded in (["not", "a", "dict"], "just a string", 42, None):
            ev = {"event_id": mesh.event_id_for("turn", mesh._canonical(decoded)),
                  "origin_node": "n", "lamport": 1,
                  "created_at": "2026-06-26T00:00:00+00:00",
                  "entity": "turn", "op": "upsert", "payload": json.dumps(decoded)}
            with self.subTest(decoded=decoded):
                self.assertFalse(mesh.apply_event(conn, ev))
        # Same crash-loop class through the op envelope field: op sits outside
        # the content hash and is bound into the oplog INSERT.
        for bad_op in ({"smuggled": True}, [1, 2], None):
            ev = self._turn_event()
            ev["op"] = bad_op
            with self.subTest(bad_op=bad_op):
                self.assertFalse(mesh.apply_event(conn, ev))
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        conn.close()

    def test_counts_must_be_whole_numbers(self):
        # SQLite would store the text, and the dashboard would add it up.
        with mesh._db() as conn:
            conn.executescript(BASE_SCHEMA)
            mesh.ensure_schema(conn)
            for bad in ("<img src=x onerror=alert(1)>", "5", -1, 1.5, True, None, 2 ** 53):
                for field in ("input_tokens", "cache_creation_tokens", "session_start"):
                    with self.subTest(field=field, bad=bad):
                        self.assertFalse(mesh.apply_event(conn, self._turn_event(**{field: bad})))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 0)

    def test_clock_that_does_not_fit_the_database_is_rejected(self):
        with mesh._db() as conn:
            conn.executescript(BASE_SCHEMA)
            mesh.ensure_schema(conn)
            # The largest one would fit, but not our own next event after it.
            for bad in (2 ** 63, 2 ** 63 - 1, float("inf"), float("nan"), -1):
                with self.subTest(lamport=bad):
                    self.assertFalse(mesh.apply_event(conn, {**self._turn_event(), "lamport": bad}))
            self.assertTrue(mesh.apply_event(conn, self._turn_event()))

    def test_peer_registry_rejects_invalid_advertise_addresses(self):
        registry = mesh._PeerRegistry({"peers": []})
        for bad in ("no-port", ":9874", "host:", "host:99999", "bad host:9874", 12345, ""):
            registry.add(bad)
        self.assertEqual(registry.all(), [])
        registry.add("192.168.1.10:9874")
        registry.add("mynode.home.arpa:9874")
        self.assertEqual(registry.all(), ["192.168.1.10:9874", "mynode.home.arpa:9874"])


class TestImportMerge(MeshTestBase):
    def test_import_merges_independent_client_without_oplog(self):
        foreign = self.tmp / "foreign.db"
        # A foreign DB that was never mesh-enabled: build it then drop its oplog.
        seed_db(foreign, "ignored", ["x1", "x2"])
        fc = sqlite3.connect(foreign)
        fc.executescript("DROP TABLE oplog;")
        fc.commit()
        fc.close()

        local = self.tmp / "local.db"
        seed_db(local, "nodeLocal", ["l1"])
        conn = sqlite3.connect(local)
        applied_first = mesh.import_database(conn, foreign, label="bob")
        applied_again = mesh.import_database(conn, foreign, label="bob")
        conn.close()

        self.assertGreater(applied_first, 0)
        self.assertEqual(applied_again, 0)  # re-import is idempotent
        self.assertEqual(turn_sessions(local), {"l1", "x1", "x2"})


class TestMeshPhaseTwoFeatures(MeshTestBase):
    def test_config_defaults_and_schema_metadata(self):
        cfg = mesh.normalize_config({"mesh_id": "test-mesh", "node_id": "nodeA"})
        self.assertEqual(cfg["log_level"], "info")
        self.assertEqual(cfg["max_retries"], 3)
        self.assertEqual(cfg["retention_days"], 0)
        db = self.tmp / "meta.db"
        conn = sqlite3.connect(db)
        try:
            mesh.ensure_schema(conn)
            row = conn.execute("SELECT value FROM mesh_meta WHERE key = 'schema_version'").fetchone()
            self.assertEqual(row[0], str(mesh.SCHEMA_VERSION))
        finally:
            conn.close()

    def test_compact_oplog_preserves_recent_history(self):
        db = self.tmp / "compact.db"
        conn = sqlite3.connect(db)
        try:
            conn.executescript(BASE_SCHEMA)
            mesh.ensure_schema(conn)
            old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
            new_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            conn.execute(
                "INSERT INTO oplog (event_id, origin_node, lamport, created_at, entity, op, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("old-1", "nodeA", 1, old_ts, "turn", "upsert", "{}"),
            )
            conn.execute(
                "INSERT INTO oplog (event_id, origin_node, lamport, created_at, entity, op, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("new-1", "nodeA", 2, new_ts, "turn", "upsert", "{}"),
            )
            conn.commit()
            summary = mesh.compact_oplog({"retention_days": 3, "retention_keep_per_origin": 1}, db_path=db)
            self.assertEqual(summary["deleted"], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], 1)
        finally:
            conn.close()

    def test_collect_health_metrics_reports_alerts(self):
        mesh.reset_metrics()
        cfg = {"mesh_id": "test-mesh", "node_id": "nodeA", "peers": ["127.0.0.1:9999"]}
        metrics = mesh.collect_health_metrics(cfg, db_path=self.tmp / "health.db")
        self.assertEqual(metrics["peer_reachability"]["total"], 1)
        self.assertEqual(metrics["alert"], "unreachable peers")
        self.assertIn("dedupe_rate", metrics)
        self.assertIn("conflict_rate", metrics)


class TestCompactionWatermark(MeshTestBase):
    """Retention must be sticky: once events are purged, anti-entropy must
    never re-pull them from a peer that still holds copies."""

    def _seed_oplog(self, db: Path, events: list[tuple[str, str]]):
        conn = sqlite3.connect(db)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        for i, (event_id, created_at) in enumerate(events):
            conn.execute(
                "INSERT INTO oplog (event_id, origin_node, lamport, created_at, entity, op, payload)"
                " VALUES (?, 'nodeX', ?, ?, 'turn', 'upsert', '{}')",
                (event_id, i, created_at),
            )
        conn.commit()
        return conn

    def test_watermark_is_advance_only(self):
        db = self.tmp / "wm.db"
        conn = self._seed_oplog(db, [])
        try:
            self.assertIsNone(mesh.compaction_watermark(conn))
            mesh.record_compaction_watermark(conn, "2026-06-20T00:00:00+00:00")
            # Loosening retention later must not move the watermark back.
            mesh.record_compaction_watermark(conn, "2026-06-01T00:00:00+00:00")
            self.assertEqual(mesh.compaction_watermark(conn), "2026-06-20T00:00:00+00:00")
            mesh.record_compaction_watermark(conn, "2026-06-25T00:00:00+00:00")
            self.assertEqual(mesh.compaction_watermark(conn), "2026-06-25T00:00:00+00:00")
        finally:
            conn.close()

    def test_compact_oplog_remembers_exactly_what_it_deleted(self):
        db = self.tmp / "compact-wm.db"
        old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).isoformat()
        new_ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        conn = self._seed_oplog(db, [("old-1", old_ts), ("new-1", new_ts)])
        try:
            mesh.compact_oplog({"retention_days": 3, "retention_keep_per_origin": 1}, db_path=db)
        finally:
            conn.close()
        conn = sqlite3.connect(db)
        try:
            self.assertEqual(
                [r[0] for r in conn.execute("SELECT event_id FROM oplog_compacted")], ["old-1"])
            # A date cutoff would also block old events this node never held.
            self.assertIsNone(mesh.compaction_watermark(conn))
        finally:
            conn.close()

    def _event_ids_response(self, db: Path, query: str) -> dict:
        handler_cls = mesh._make_mesh_handler(
            {"mesh_id": "m", "enabled": True},
            mesh._PeerRegistry({"peers": []}),
            "test",
            db_path=db,
        )
        handler = handler_cls.__new__(handler_cls)
        handler.path = query
        sent = {}
        handler._send_json = lambda obj, status=200, compress=None: sent.update(obj=obj, status=status)
        handler._require_peer = lambda presented: True
        handler.do_GET()
        return sent["obj"]

    def test_event_ids_respects_since_watermark(self):
        db = self.tmp / "ids.db"
        conn = self._seed_oplog(db, [
            ("purged-1", "2026-06-01T00:00:00+00:00"),
            ("kept-1", "2026-06-26T00:00:00+00:00"),
        ])
        conn.close()
        without = self._event_ids_response(db, "/mesh/event-ids?mesh_id=m&origin=nodeX")
        self.assertEqual(sorted(without["ids"]), ["kept-1", "purged-1"])
        with_since = self._event_ids_response(
            db, "/mesh/event-ids?mesh_id=m&origin=nodeX&since=2026-06-15T00:00:00%2B00:00")
        self.assertEqual(with_since["ids"], ["kept-1"])  # purged events are never re-offered

    def test_sync_with_peer_passes_local_watermark(self):
        db_a = self.tmp / "a.db"
        conn = self._seed_oplog(db_a, [])
        try:
            # record_compaction_watermark leaves the transaction to the caller
            # (same contract as emit_event); commit so close() doesn't roll it back.
            mesh.record_compaction_watermark(conn, "2026-06-15T00:00:00+00:00")
            conn.commit()
        finally:
            conn.close()
        requested = []

        def fake_get_json(peer, path, timeout=5.0):
            requested.append(path)
            if "/mesh/hello" in path:
                return {"ok": True, "schema_version": mesh.SCHEMA_VERSION, "app_version": "test"}
            if "/mesh/digest" in path:
                return {"fingerprints": {"nodeX": "f" * 64}}
            return {"ids": []}

        orig_db = mesh.DB_PATH
        orig_get = mesh._get_json
        mesh.DB_PATH = db_a
        mesh._get_json = fake_get_json
        try:
            mesh.sync_with_peer({"mesh_id": "m", "node_id": "nodeA", "peers": []},
                                "127.0.0.1:9999")
        finally:
            mesh._get_json = orig_get
            mesh.DB_PATH = orig_db
        ids_paths = [p for p in requested if "/mesh/event-ids" in p]
        self.assertTrue(ids_paths)
        self.assertIn("since=2026-06-15T00", ids_paths[0])


class TestSyncAfterPurge(MeshTestBase):
    """Deleting events on one node must neither stop newer events from
    replicating nor hide history the node never received."""

    MESH_ID = "m-abcd1234"

    def _cfg(self, node: str, **extra) -> dict:
        return {"enabled": True, "mesh_id": self.MESH_ID, "node_id": node,
                "peers": [], "max_retries": 0, **extra}

    def _node(self, node: str) -> tuple[Path, str]:
        db = self.tmp / f"{node}.db"
        conn = mesh.connect(db)
        conn.executescript(BASE_SCHEMA)
        mesh.ensure_schema(conn)
        conn.close()
        cfg = self._cfg(node)
        server = mesh._ThreadingHTTPServer(
            ("127.0.0.1", 0),
            mesh._make_mesh_handler(cfg, mesh._PeerRegistry(cfg), "test", db),
        )
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return db, f"127.0.0.1:{server.server_address[1]}"

    def _turn(self, db: Path, node: str, session: str, days_ago: float) -> None:
        at = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
        payload = mesh.turn_payload({
            "session_id": session, "turn_id": "turn-1", "recorded_at": at,
            "stop_reason": "end_turn", "input_tokens": 1, "output_tokens": 1,
            "cache_read_tokens": 0, "cache_creation_tokens": 0,
            "cwd": "/tmp", "git_branch": "main", "model_key": "claude-opus-4-8",
            "machine_id": node,
        })
        with mesh._db(db) as conn:
            mesh.emit_event(conn, node, "turn", payload)
            mesh._project_turn(conn, payload)

    def _pull(self, db: Path, node: str, peer: str) -> int:
        mesh.DB_PATH = db
        return mesh.sync_with_peer(self._cfg(node), peer)

    def test_new_turns_replicate_after_the_origin_purged_old_ones(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        for i in range(5):
            self._turn(db_a, "nodeA", f"old-{i}", days_ago=40)
        self.assertEqual(self._pull(db_b, "nodeB", peer_a), 5)
        with mesh._db(db_a) as conn:
            hook.purge_old_records(conn, 30)
        self._turn(db_a, "nodeA", "after-purge", days_ago=0)
        self._pull(db_b, "nodeB", peer_a)
        self.assertIn("after-purge", turn_sessions(db_b))
        # Retention on A deletes nothing on B.
        self.assertEqual(len(turn_sessions(db_b)), 6)

    def test_equal_counts_with_different_events_still_sync(self):
        # One event purged per event added keeps the count constant.
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        self._turn(db_a, "nodeA", "old", days_ago=40)
        self._pull(db_b, "nodeB", peer_a)
        with mesh._db(db_a) as conn:
            hook.purge_old_records(conn, 30)
        self._turn(db_a, "nodeA", "replacement", days_ago=0)
        self._pull(db_b, "nodeB", peer_a)
        self.assertIn("replacement", turn_sessions(db_b))

    def test_compact_does_not_hide_history_never_received(self):
        db_c, _ = self._node("nodeC")
        db_d, peer_d = self._node("nodeD")
        self._turn(db_c, "nodeC", "c-old", days_ago=9)
        self._turn(db_c, "nodeC", "c-new", days_ago=0)
        self._turn(db_d, "nodeD", "offline-9-days", days_ago=9)
        result = mesh.compact_oplog(
            self._cfg("nodeC", retention_days=7, retention_keep_per_origin=0), db_path=db_c)
        self.assertEqual(result["deleted"], 1)
        self._pull(db_c, "nodeC", peer_d)
        self.assertIn("offline-9-days", turn_sessions(db_c))

    def test_compacted_events_are_not_pulled_back(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        self._turn(db_a, "nodeA", "old", days_ago=9)
        self._turn(db_a, "nodeA", "new", days_ago=0)
        self._pull(db_b, "nodeB", peer_a)
        mesh.compact_oplog(
            self._cfg("nodeB", retention_days=7, retention_keep_per_origin=0), db_path=db_b)
        self.assertEqual(self._pull(db_b, "nodeB", peer_a), 0)
        self.assertEqual(event_count(db_b), 1)
        self.assertEqual(turn_sessions(db_b), {"old", "new"})  # usage is untouched

    def test_purged_history_is_not_pulled_back(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        self._turn(db_a, "nodeA", "old", days_ago=40)
        self._turn(db_a, "nodeA", "new", days_ago=0)
        self._pull(db_b, "nodeB", peer_a)
        with mesh._db(db_b) as conn:
            hook.purge_old_records(conn, 30)
        self._pull(db_b, "nodeB", peer_a)
        self.assertEqual(turn_sessions(db_b), {"new"})

    def test_history_purged_while_syncing_is_not_pulled_back(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        self._turn(db_a, "nodeA", "old", days_ago=40)
        self._turn(db_a, "nodeA", "new", days_ago=0)
        orig = mesh._post_json
        self.addCleanup(setattr, mesh, "_post_json", orig)

        def purge_first(*args, **kwargs):
            with mesh._db(db_b) as conn:
                hook.purge_old_records(conn, 30)
            return orig(*args, **kwargs)

        mesh._post_json = purge_first
        self._pull(db_b, "nodeB", peer_a)
        self.assertEqual(turn_sessions(db_b), {"new"})
        self.assertEqual(event_count(db_b), 1)

    def test_event_that_could_not_be_stored_is_asked_for_again(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        for session in ("fails", "works"):
            self._turn(db_a, "nodeA", session, days_ago=0)
        orig = mesh._project_turn
        self.addCleanup(setattr, mesh, "_project_turn", orig)

        def failing(conn, p):
            orig(conn, p)
            if p["session_id"] == "fails":
                raise sqlite3.OperationalError("disk I/O error")
            return True

        mesh._project_turn = failing
        for _ in range(2):  # the second time there is nothing else to pull
            self._pull(db_b, "nodeB", peer_a)
            self.assertEqual(turn_sessions(db_b), {"works"})
            self.assertEqual(event_count(db_b), 1)
        mesh._project_turn = orig
        self.assertEqual(self._pull(db_b, "nodeB", peer_a), 1)
        self.assertEqual(turn_sessions(db_b), {"fails", "works"})

    def test_fingerprints_follow_every_change(self):
        db, _ = self._node("nodeA")

        def check(sessions):
            with mesh._db(db) as conn:
                held = mesh.origin_fingerprints(conn)
                self.assertEqual(held, mesh.origin_fingerprints(conn))
                mesh._FINGERPRINTS.clear()
                self.assertEqual(held, mesh.origin_fingerprints(conn))
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM oplog").fetchone()[0], sessions)
            return held.get("nodeA")

        seen = [check(0)]
        self._turn(db, "nodeA", "old", days_ago=40)
        seen.append(check(1))
        # Everything is purged and one event added: same count, row and clock.
        with mesh._db(db) as conn:
            hook.purge_old_records(conn, 30)
        self._turn(db, "nodeA", "new", days_ago=0)
        seen.append(check(1))
        self._turn(db, "nodeA", "newer", days_ago=0)
        seen.append(check(2))
        self.assertEqual(len(set(seen)), 4)

    def test_settled_peers_do_not_refetch_event_ids_every_round(self):
        db_a, peer_a = self._node("nodeA")
        db_b, _ = self._node("nodeB")
        for i in range(3):
            self._turn(db_a, "nodeA", f"old-{i}", days_ago=40)
        self._turn(db_a, "nodeA", "new", days_ago=0)
        self._pull(db_b, "nodeB", peer_a)
        with mesh._db(db_a) as conn:
            hook.purge_old_records(conn, 30)  # the two sets now differ for good
        self._pull(db_b, "nodeB", peer_a)
        paths = []
        orig = mesh._get_json
        self.addCleanup(setattr, mesh, "_get_json", orig)

        def recording(peer, path, timeout=5.0):
            paths.append(path)
            return orig(peer, path, timeout)

        mesh._get_json = recording
        self._pull(db_b, "nodeB", peer_a)
        self.assertTrue(paths)
        self.assertEqual([p for p in paths if "/mesh/event-ids" in p], [])


class TestTwoNodeConvergence(MeshTestBase):
    def _serve(self, cfg, db_path):
        port, listen_socket = self._reserve_port()
        self._spawn_mesh_node(db_path, cfg["node_id"], cfg["mesh_id"], port, listen_socket=listen_socket)
        return port

    def test_bidirectional_convergence_and_idempotency(self):
        db_a = self.tmp / "a.db"
        db_b = self.tmp / "b.db"
        seed_db(db_a, "nodeA", ["a1", "a2", "a3"])
        seed_db(db_b, "nodeB", ["b1", "b2"])
        cfg_a = {"mesh_id": "test-mesh", "node_id": "nodeA", "peers": []}
        cfg_b = {"mesh_id": "test-mesh", "node_id": "nodeB", "peers": []}

        port_a = self._serve(cfg_a, db_a)
        port_b = self._serve(cfg_b, db_b)

        # A pulls from B (local DB = A), then B pulls from A (local DB = B).
        mesh.DB_PATH = db_a
        applied_ab = mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}")
        mesh.DB_PATH = db_b
        applied_ba = mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_a}")

        self.assertGreater(applied_ab, 0)
        self.assertGreater(applied_ba, 0)
        all_sessions = {"a1", "a2", "a3", "b1", "b2"}
        self.assertEqual(turn_sessions(db_a), all_sessions)
        self.assertEqual(turn_sessions(db_b), all_sessions)
        self.assertEqual(event_count(db_a), event_count(db_b))

        def turn_rows(path: Path):
            conn = sqlite3.connect(path)
            try:
                return conn.execute(
                    "SELECT session_id, turn_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, machine_id, tool_counts FROM turns ORDER BY session_id, turn_id"
                ).fetchall()
            finally:
                conn.close()

        self.assertEqual(turn_rows(db_a), turn_rows(db_b))
        # Counts per tool travel with the turn; the calls themselves do not.
        for path, own in ((db_a, 3), (db_b, 2)):
            conn = sqlite3.connect(path)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0], own)
            conn.close()

        # Second round converges with nothing new to apply.
        mesh.DB_PATH = db_a
        self.assertEqual(mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}"), 0)

    def test_three_node_convergence_with_offline_rejoin(self):
        db_a = self.tmp / "a.db"
        db_b = self.tmp / "b.db"
        db_c = self.tmp / "c.db"
        seed_db(db_a, "nodeA", ["a1"])
        seed_db(db_b, "nodeB", ["b1"])
        seed_db(db_c, "nodeC", ["c1"])

        cfg_a = {"mesh_id": "test-mesh", "node_id": "nodeA", "peers": []}
        cfg_b = {"mesh_id": "test-mesh", "node_id": "nodeB", "peers": []}
        cfg_c = {"mesh_id": "test-mesh", "node_id": "nodeC", "peers": []}

        port_a = self._serve(cfg_a, db_a)
        port_b = self._serve(cfg_b, db_b)

        def add_activity(path: Path, node_id: str, session_id: str, turn_id: str):
            conn = sqlite3.connect(path)
            try:
                mesh.ensure_schema(conn)
                model_id = mesh.ensure_model_row(conn, "claude-opus-4-8")
                conn.execute(
                    """INSERT INTO turns (
                            session_id, turn_id, recorded_at, stop_reason,
                            input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                            cwd, git_branch, model, model_id)
                        VALUES (?, ?, ?, 'end_turn', 200, 100, 10, 5, '/tmp', 'main', ?, ?)""",
                    (session_id, turn_id, "2026-06-26T10:30:00+00:00", "claude-opus-4-8", model_id),
                )
                turn_pk = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                conn.execute(
                    """INSERT INTO tool_calls (
                            uid, turn_pk, session_id, turn_id, recorded_at,
                            tool_name, tool_input, exit_code, error)
                        VALUES (?, ?, ?, ?, ?, 'Bash', '{}', 0, NULL)""",
                    (f"{node_id}-tc-{session_id}", turn_pk, session_id, turn_id,
                     "2026-06-26T10:30:00+00:00"),
                )
                mesh.backfill(conn, node_id)
            finally:
                conn.close()

        def fetch_turn_rows(path: Path):
            conn = sqlite3.connect(path)
            try:
                return conn.execute(
                    "SELECT session_id, turn_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, machine_id, tool_counts FROM turns ORDER BY session_id, turn_id"
                ).fetchall()
            finally:
                conn.close()

        # C stays offline while A and B create and exchange their own records.
        add_activity(db_a, "nodeA", "a2", "turn-2")
        add_activity(db_b, "nodeB", "b2", "turn-2")
        mesh.DB_PATH = db_a
        mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}")
        mesh.DB_PATH = db_b
        mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_a}")

        self.assertEqual(fetch_turn_rows(db_a), fetch_turn_rows(db_b))

        port_c = self._serve(cfg_c, db_c)
        add_activity(db_c, "nodeC", "c2", "turn-2")

        for _ in range(2):
            mesh.DB_PATH = db_a
            mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}")
            mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_c}")
            mesh.DB_PATH = db_b
            mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_a}")
            mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_c}")
            mesh.DB_PATH = db_c
            mesh.sync_with_peer(cfg_c, f"127.0.0.1:{port_a}")
            mesh.sync_with_peer(cfg_c, f"127.0.0.1:{port_b}")

        self.assertEqual(fetch_turn_rows(db_a), fetch_turn_rows(db_b))
        self.assertEqual(fetch_turn_rows(db_b), fetch_turn_rows(db_c))
        self.assertEqual(event_count(db_a), event_count(db_b))
        self.assertEqual(event_count(db_b), event_count(db_c))

    def test_new_node_imports_historical_and_recent_records(self):
        db_a = self.tmp / "a.db"
        db_b = self.tmp / "b.db"
        db_joiner = self.tmp / "joiner.db"
        seed_db(db_a, "nodeA", ["a1"])
        seed_db(db_b, "nodeB", ["b1"])

        conn_joiner = sqlite3.connect(db_joiner)
        try:
            conn_joiner.executescript(BASE_SCHEMA)
            mesh.ensure_schema(conn_joiner)
            model_id = mesh.ensure_model_row(conn_joiner, "claude-opus-4-8")
            conn_joiner.execute(
                """INSERT INTO turns (
                        session_id, turn_id, recorded_at, stop_reason,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        cwd, git_branch, model, model_id)
                    VALUES (?, ?, ?, 'end_turn', 10, 5, 0, 0, '/tmp', 'main', ?, ?)""",
                ("pre-mesh", "turn-1", "2026-06-25T09:00:00+00:00", "claude-opus-4-8", model_id),
            )
            pre_turn_pk = conn_joiner.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn_joiner.execute(
                """INSERT INTO tool_calls (
                        uid, turn_pk, session_id, turn_id, recorded_at,
                        tool_name, tool_input, exit_code, error)
                    VALUES (?, ?, ?, ?, ?, 'Bash', '{}', 0, NULL)""",
                ("joiner-pre", pre_turn_pk, "pre-mesh", "turn-1", "2026-06-25T09:00:00+00:00"),
            )
            conn_joiner.execute(
                """INSERT INTO turns (
                        session_id, turn_id, recorded_at, stop_reason,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        cwd, git_branch, model, model_id)
                    VALUES (?, ?, ?, 'end_turn', 40, 20, 1, 0, '/tmp', 'main', ?, ?)""",
                ("concurrent", "turn-1", "2026-06-26T10:00:00+00:00", "claude-opus-4-8", model_id),
            )
            concurrent_turn_pk = conn_joiner.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn_joiner.execute(
                """INSERT INTO tool_calls (
                        uid, turn_pk, session_id, turn_id, recorded_at,
                        tool_name, tool_input, exit_code, error)
                    VALUES (?, ?, ?, ?, ?, 'Bash', '{}', 0, NULL)""",
                ("joiner-concurrent", concurrent_turn_pk, "concurrent", "turn-1", "2026-06-26T10:00:00+00:00"),
            )
            conn_joiner.execute(
                """INSERT INTO turns (
                        session_id, turn_id, recorded_at, stop_reason,
                        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                        cwd, git_branch, model, model_id)
                    VALUES (?, ?, ?, 'end_turn', 80, 40, 2, 1, '/tmp', 'main', ?, ?)""",
                ("newer", "turn-1", "2026-06-26T12:00:00+00:00", "claude-opus-4-8", model_id),
            )
            newer_turn_pk = conn_joiner.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn_joiner.execute(
                """INSERT INTO tool_calls (
                        uid, turn_pk, session_id, turn_id, recorded_at,
                        tool_name, tool_input, exit_code, error)
                    VALUES (?, ?, ?, ?, ?, 'Bash', '{}', 0, NULL)""",
                ("joiner-newer", newer_turn_pk, "newer", "turn-1", "2026-06-26T12:00:00+00:00"),
            )
            conn_joiner.commit()
            mesh.backfill(conn_joiner, "nodeJoiner")
            conn_joiner.commit()
        finally:
            conn_joiner.close()

        cfg_a = {"mesh_id": "test-mesh", "node_id": "nodeA", "peers": []}
        cfg_b = {"mesh_id": "test-mesh", "node_id": "nodeB", "peers": []}
        port_a = self._serve(cfg_a, db_a)
        port_b = self._serve(cfg_b, db_b)

        mesh.DB_PATH = db_a
        mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}")
        mesh.DB_PATH = db_b
        mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_a}")

        # Joiner imports existing history first, then catches up with the mesh.
        conn_joiner = sqlite3.connect(db_joiner)
        try:
            mesh.ensure_schema(conn_joiner)
            mesh.import_database(conn_joiner, db_a, label="joiner-from-a")
            mesh.import_database(conn_joiner, db_b, label="joiner-from-b")
            conn_joiner.commit()
        finally:
            conn_joiner.close()

        # The mesh then pulls from the joiner and converges.
        port_joiner = self._serve({"mesh_id": "test-mesh", "node_id": "nodeJoiner", "peers": []}, db_joiner)
        mesh.DB_PATH = db_a
        mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_joiner}")
        mesh.DB_PATH = db_b
        mesh.sync_with_peer(cfg_b, f"127.0.0.1:{port_joiner}")

        def fetch_turn_rows(path: Path):
            conn = sqlite3.connect(path)
            try:
                return conn.execute(
                    "SELECT session_id, turn_id, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, machine_id, tool_counts FROM turns ORDER BY session_id, turn_id"
                ).fetchall()
            finally:
                conn.close()

        self.assertEqual(fetch_turn_rows(db_a), fetch_turn_rows(db_b))
        self.assertEqual(fetch_turn_rows(db_b), fetch_turn_rows(db_joiner))
        self.assertEqual(event_count(db_a), event_count(db_b))
        self.assertEqual(event_count(db_b), event_count(db_joiner))

    def test_mesh_id_mismatch_blocks_replication(self):
        db_a = self.tmp / "a.db"
        db_b = self.tmp / "b.db"
        seed_db(db_a, "nodeA", ["a1"])
        seed_db(db_b, "nodeB", ["b1"])
        cfg_b = {"mesh_id": "their-mesh", "node_id": "nodeB", "peers": []}
        port_b = self._serve(cfg_b, db_b)

        cfg_a = {"mesh_id": "my-mesh", "node_id": "nodeA", "peers": []}
        mesh.DB_PATH = db_a
        applied = mesh.sync_with_peer(cfg_a, f"127.0.0.1:{port_b}")
        self.assertEqual(applied, 0)
        self.assertEqual(turn_sessions(db_a), {"a1"})  # nothing leaked across meshes


class TestSubnetDiscovery(MeshTestBase):
    def test_subnets_from_ips_deduplicates_and_masks(self):
        subnets = mesh.subnets_from_ips(
            ["192.168.1.50", "192.168.1.99", "10.0.0.4", "127.0.0.1"]
        )
        self.assertIn("192.168.1.0/24", subnets)
        self.assertIn("10.0.0.0/24", subnets)
        # 192.168.1.50 and .99 collapse to one /24
        self.assertEqual(len([s for s in subnets if s.startswith("192.168.1.")]), 1)

    def test_hosts_for_subnets_respects_cap(self):
        hosts = mesh._hosts_for_subnets(["10.0.0.0/24"], cap=5)
        self.assertEqual(len(hosts), 5)
        self.assertEqual(hosts[0], "10.0.0.1")

    def test_scan_reaches_the_real_network_despite_large_virtual_ones(self):
        self.addCleanup(setattr, mesh, "detect_lan_ip", mesh.detect_lan_ip)
        mesh.detect_lan_ip = lambda *args: "10.20.30.40"
        subnets = ["172.20.0.0/20", "192.168.56.0/24", "10.20.30.0/24", "nonsense"]
        hosts = mesh._hosts_for_subnets(subnets, cap=600)
        self.assertEqual(len(hosts), 600)
        self.assertEqual(hosts[0], "10.20.30.1")
        for prefix, count in (("10.20.30.", 254), ("192.168.56.", 254), ("172.20.", 92)):
            self.assertEqual(sum(h.startswith(prefix) for h in hosts), count)
        # A network larger than the cap is scanned around this machine.
        hosts = mesh._hosts_for_subnets(["10.20.0.0/16"], cap=600)
        self.assertEqual((len(hosts), hosts[0], hosts[-1]), (600, "10.20.28.252", "10.20.31.83"))
        mesh.detect_lan_ip = lambda *args: "10.20.0.7"
        self.assertEqual(mesh._hosts_for_subnets(["10.20.0.0/16"], cap=600)[0], "10.20.0.1")

    def test_netmask_to_prefix_accepts_hex_dotted_and_bare(self):
        self.assertEqual(mesh._netmask_to_prefix("0xffffff00"), 24)
        self.assertEqual(mesh._netmask_to_prefix("255.255.254.0"), 23)
        self.assertEqual(mesh._netmask_to_prefix("16"), 16)
        self.assertIsNone(mesh._netmask_to_prefix("not-a-mask"))

    def test_parse_ip_addr_output_uses_real_prefix(self):
        text = (
            "1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: eth0    inet 192.168.1.50/23 brd 192.168.1.255 scope global eth0\n"
        )
        self.assertEqual(mesh._parse_ip_addr_output(text),
                         [("127.0.0.1", 8), ("192.168.1.50", 23)])

    def test_parse_ifconfig_output_hex_and_dotted_masks(self):
        hexed = mesh._parse_ifconfig_output(
            "inet 10.0.0.5 netmask 0xffffff00 broadcast 10.0.0.255")
        self.assertEqual(hexed, [("10.0.0.5", 24)])
        dotted = mesh._parse_ifconfig_output(
            "inet 172.16.0.9  netmask 255.255.254.0  broadcast 172.16.1.255")
        self.assertEqual(dotted, [("172.16.0.9", 23)])

    def test_parse_windows_ipconfig_pairs_ip_and_mask(self):
        text = (
            "   IPv4 Address. . . . . . . . . . . : 192.168.0.20\n"
            "   Subnet Mask . . . . . . . . . . . : 255.255.255.0\n"
        )
        self.assertEqual(mesh._parse_windows_ipconfig_output(text),
                         [("192.168.0.20", 24)])

    def test_list_local_subnets_derives_from_active_nics(self):
        # Real NIC enumeration: subnets come from the interface netmask, not a
        # hard-coded /24. Assert each returned subnet is the network address of
        # a detected interface at its real prefix length.
        ifaces = mesh.list_local_interfaces()
        subnets = mesh.list_local_subnets()
        self.assertIsInstance(subnets, list)
        for ip, prefix in ifaces:
            expected = str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))
            self.assertIn(expected, subnets)

    def test_list_local_subnets_falls_back_when_no_interfaces(self):
        orig = mesh.list_local_interfaces
        mesh.list_local_interfaces = lambda: []
        try:
            subnets = mesh.list_local_subnets(fallback_prefix=24)
        finally:
            mesh.list_local_interfaces = orig
        for cidr in subnets:
            self.assertTrue(cidr.endswith("/24"))

    def test_group_meshes_marks_current_and_counts_nodes(self):
        hellos = [
            {"mesh_id": "home-aaaa1111", "node_id": "n1", "advertise": "192.168.1.10:9874"},
            {"mesh_id": "home-aaaa1111", "node_id": "n2", "advertise": "192.168.1.11:9874"},
            {"mesh_id": "lab-bbbb2222", "node_id": "n3", "advertise": "192.168.1.12:9874"},
        ]
        grouped = mesh._group_meshes(hellos, current_mesh_id="home-aaaa1111")
        by_id = {m["mesh_id"]: m for m in grouped}
        self.assertTrue(by_id["home-aaaa1111"]["is_current"])
        self.assertEqual(by_id["home-aaaa1111"]["node_count"], 2)
        self.assertEqual(by_id["home-aaaa1111"]["name"], "home")
        self.assertEqual(by_id["home-aaaa1111"]["suffix"], "aaaa1111")
        self.assertFalse(by_id["lab-bbbb2222"]["is_current"])
        self.assertEqual(by_id["lab-bbbb2222"]["node_count"], 1)

    def test_probe_node_and_discover_find_live_mesh(self):
        db_a = self.tmp / "a.db"
        seed_db(db_a, "nodeA", ["a1"])
        port, listen_socket = self._reserve_port()
        self._spawn_mesh_node(db_a, "nodeA", "home-cccc3333", port, listen_socket=listen_socket)

        with urllib.request.urlopen(f"http://127.0.0.1:{port}/mesh/hello", timeout=0.5) as resp:
            anonymous = json.loads(resp.read().decode("utf-8"))
        self.assertFalse(anonymous["ok"])
        self.assertFalse(anonymous["mesh_id_match"])
        self.assertNotIn("mesh_id", anonymous)

        # Without a mesh id to compare, discovery only reports that a
        # drachometer node lives here.
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/mesh/discover", timeout=0.5) as resp:
            discovered = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(discovered["ok"])
        self.assertFalse(discovered["mesh_id_match"])
        self.assertNotIn("mesh_id", discovered)
        self.assertNotIn("node_id", discovered)

        # A caller who already knows the mesh id gets a yes/no match answer.
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}{mesh._mesh_path('/mesh/discover', 'home-cccc3333')}",
            timeout=0.5,
        ) as resp:
            matched = json.loads(resp.read().decode("utf-8"))
        self.assertTrue(matched["mesh_id_match"])
        self.assertNotIn("mesh_id", matched)
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}{mesh._mesh_path('/mesh/discover', 'wrong-ffffffff')}",
            timeout=0.5,
        ) as resp:
            mismatched = json.loads(resp.read().decode("utf-8"))
        self.assertFalse(mismatched["mesh_id_match"])

        hello = mesh.probe_node("127.0.0.1", port, mesh_id="home-cccc3333")
        self.assertIsNotNone(hello)
        self.assertEqual(hello["mesh_id"], "home-cccc3333")
        self.assertEqual(hello["advertise"], f"127.0.0.1:{port}")

        mesh.save_config(mesh.normalize_config({
            "enabled": True,
            "mesh_id": "home-cccc3333",
            "node_id": "local-node",
        }))

        # A /30 over loopback includes 127.0.0.1 as a scannable host.
        result = mesh.discover_meshes(port=port, subnets=["127.0.0.0/30"])
        ids = {m["mesh_id"] for m in result["meshes"]}
        self.assertIn("home-cccc3333", ids)
        self.assertEqual(result["unmatched_nodes"], [])

    def test_discover_scans_report_other_nodes_without_mesh_ids(self):
        # Nodes from a different mesh show up as reachable drachometer nodes
        # and are listed by address only.
        db_a = self.tmp / "a.db"
        seed_db(db_a, "nodeA", ["a1"])
        port, listen_socket = self._reserve_port()
        self._spawn_mesh_node(db_a, "nodeA", "lab-dddd4444", port, listen_socket=listen_socket)

        mesh.CONFIG_PATH = self.tmp / "mesh.json"
        mesh.save_config(mesh.normalize_config({
            "enabled": True,
            "mesh_id": "home-cccc3333",
            "node_id": "local-node",
        }))

        result = mesh.discover_meshes(port=port, subnets=["127.0.0.0/30"])
        self.assertEqual(result["current_mesh_id"], "home-cccc3333")
        self.assertEqual(result["meshes"], [])  # no node answered for OUR mesh
        self.assertEqual(len(result["unmatched_nodes"]), 1)
        self.assertEqual(result["unmatched_nodes"][0]["advertise"], f"127.0.0.1:{port}")
        self.assertNotIn("mesh_id", result["unmatched_nodes"][0])

    def test_discover_matches_same_mesh_nodes_when_enabled(self):
        db_a = self.tmp / "a.db"
        seed_db(db_a, "nodeA", ["a1"])
        port, listen_socket = self._reserve_port()
        self._spawn_mesh_node(db_a, "nodeA", "lab-dddd4444", port, listen_socket=listen_socket)

        mesh.CONFIG_PATH = self.tmp / "mesh.json"
        mesh.save_config(mesh.normalize_config({
            "enabled": True,
            "mesh_id": "lab-dddd4444",
            "node_id": "local-node",
        }))

        result = mesh.discover_meshes(port=port, subnets=["127.0.0.0/30"])
        by_id = {m["mesh_id"]: m for m in result["meshes"]}
        self.assertIn("lab-dddd4444", by_id)
        self.assertTrue(by_id["lab-dddd4444"]["is_current"])
        self.assertEqual(by_id["lab-dddd4444"]["node_count"], 1)
        self.assertEqual(result["unmatched_nodes"], [])

    def test_discover_meshes_works_without_current_mesh(self):
        db_a = self.tmp / "a.db"
        seed_db(db_a, "nodeA", ["a1"])
        port, listen_socket = self._reserve_port()
        self._spawn_mesh_node(db_a, "nodeA", "lab-dddd4444", port, listen_socket=listen_socket)

        mesh.CONFIG_PATH = self.tmp / "mesh.json"
        if mesh.CONFIG_PATH.exists():
            mesh.CONFIG_PATH.unlink()
        result = mesh.discover_meshes(port=port, subnets=["127.0.0.0/30"])
        self.assertIsNone(result["current_mesh_id"])
        self.assertEqual(result["meshes"], [])
        self.assertEqual(
            [n["advertise"] for n in result["unmatched_nodes"]], [f"127.0.0.1:{port}"]
        )

    def test_probe_node_rejects_non_mesh_port(self):
        port, _ = self._reserve_port()  # bound but not a mesh server
        self.assertIsNone(mesh.probe_node("127.0.0.1", port, timeout=0.3))


class TestPeerRediscovery(MeshTestBase):
    def setUp(self):
        super().setUp()
        mesh._RUNTIME["peer_fail_counts"] = {}
        mesh._RUNTIME["peer_last_rediscovery"] = {}

    def test_note_peer_failure_triggers_rediscovery_at_threshold_then_cooldown(self):
        calls = []
        orig = mesh._rediscover_peer
        mesh._rediscover_peer = lambda cfg, registry, peer: calls.append(peer)
        self.addCleanup(setattr, mesh, "_rediscover_peer", orig)

        cfg = {"mesh_id": "home-aaaa1111"}
        registry = mesh._PeerRegistry(dict(cfg, peers=[]))
        peer = "172.31.75.101:9874"

        for _ in range(mesh.PEER_FAIL_THRESHOLD - 1):
            mesh._note_peer_failure(cfg, registry, peer)
        self.assertEqual(calls, [])  # not dark yet

        mesh._note_peer_failure(cfg, registry, peer)
        self.assertEqual(calls, [peer])  # crossed the threshold -> rediscovery fires

        mesh._note_peer_failure(cfg, registry, peer)
        self.assertEqual(calls, [peer])  # still within cooldown -> no second scan

        mesh._RUNTIME["peer_last_rediscovery"][peer] -= mesh.REDISCOVERY_COOLDOWN_SECONDS + 1
        mesh._note_peer_failure(cfg, registry, peer)
        self.assertEqual(calls, [peer, peer])  # cooldown elapsed -> scans again

    def test_rediscover_peer_adopts_matching_mesh_and_ignores_others(self):
        seen_args = {}

        def fake_discover_meshes(port=None, subnets=None, **kwargs):
            seen_args["port"] = port
            seen_args["subnets"] = subnets
            return {"meshes": [
                {"mesh_id": "home-aaaa1111", "nodes": [
                    {"advertise": "172.31.75.55:9999", "node_id": "nodeB"},
                ]},
                {"mesh_id": "lab-bbbb2222", "nodes": [
                    {"advertise": "172.31.75.66:9999", "node_id": "other"},
                ]},
            ]}

        orig = mesh.discover_meshes
        mesh.discover_meshes = fake_discover_meshes
        self.addCleanup(setattr, mesh, "discover_meshes", orig)

        cfg = {"mesh_id": "home-aaaa1111"}
        registry = mesh._PeerRegistry(dict(cfg, peers=[]))
        mesh._rediscover_peer(cfg, registry, "172.31.75.101:9999")

        self.assertEqual(seen_args["port"], 9999)
        self.assertEqual(seen_args["subnets"], ["172.31.75.0/24"])
        self.assertIn("172.31.75.55:9999", registry.all())
        self.assertNotIn("172.31.75.66:9999", registry.all())


class TestPropagationTracking(MeshTestBase):
    def setUp(self):
        super().setUp()
        mesh._RUNTIME["prop_seconds"] = mesh.deque(maxlen=mesh.PROPAGATION_WINDOW)
        mesh._RUNTIME["prop_recorded"] = set()

    def test_records_only_events_present_on_all_active_peers(self):
        now = mesh.time.time()
        rows = [
            ("e1", "2026-06-26T10:00:00+00:00"),
            ("e2", "2026-06-26T10:00:00+00:00"),
        ]
        peer_has = {"p1": {"e1", "e2"}, "p2": {"e1"}}  # e2 missing on p2
        recorded = mesh._record_propagations(rows, peer_has, now)
        self.assertEqual(recorded, 1)  # only e1 fully propagated
        self.assertIsNotNone(mesh.mean_propagation_seconds())

    def test_events_are_not_double_counted(self):
        now = mesh.time.time()
        rows = [("e1", "2026-06-26T10:00:00+00:00")]
        peer_has = {"p1": {"e1"}}
        self.assertEqual(mesh._record_propagations(rows, peer_has, now), 1)
        self.assertEqual(mesh._record_propagations(rows, peer_has, now), 0)

    def test_rolling_window_keeps_last_15(self):
        now = mesh.time.time()
        rows = [(f"e{i}", "2026-06-26T10:00:00+00:00") for i in range(20)]
        peer_has = {"p1": {f"e{i}" for i in range(20)}}
        mesh._record_propagations(rows, peer_has, now)
        self.assertEqual(len(mesh._RUNTIME["prop_seconds"]), mesh.PROPAGATION_WINDOW)

    def test_no_active_peers_records_nothing(self):
        self.assertEqual(
            mesh._record_propagations([("e1", "2026-06-26T10:00:00+00:00")], {}, mesh.time.time()),
            0,
        )
        self.assertIsNone(mesh.mean_propagation_seconds())

    def test_existing_propagation_ids_seeds_backlog_for_restart(self):
        # Regression test: restarting the mesh used to wipe prop_recorded and
        # re-time already-propagated backlog events using their true (old)
        # created_at, inflating "Mean propagation" with calendar age/downtime
        # instead of real replication latency. start_mesh() now seeds
        # prop_recorded with _existing_propagation_ids() so backlog present at
        # startup is never (re)timed as a fresh completion.
        db = self.tmp / "seed.db"
        conn = sqlite3.connect(db)
        try:
            mesh.ensure_schema(conn)
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=23)).isoformat()
            conn.execute(
                "INSERT INTO oplog (event_id, origin_node, lamport, created_at, entity, op, payload) VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("stale-1", "nodeA", 1, old_ts, "turn", "upsert", "{}"),
            )
            conn.commit()
            seeded = mesh._existing_propagation_ids(conn, "nodeA")
            self.assertIn("stale-1", seeded)

            # Simulate what start_mesh() now does before the daemon's first
            # sync round: seed prop_recorded from the backlog up front.
            mesh._RUNTIME["prop_recorded"] = seeded
            rows = [("stale-1", old_ts)]
            peer_has = {"p1": {"stale-1"}}  # peer already fully caught up
            recorded = mesh._record_propagations(rows, peer_has, mesh.time.time())
            self.assertEqual(recorded, 0)  # not (re)timed -- it's pre-existing backlog
            self.assertIsNone(mesh.mean_propagation_seconds())
        finally:
            conn.close()


class TestRuntimeControl(MeshTestBase):
    def setUp(self):
        super().setUp()
        # A base schema so backfill during create/join has a turns table.
        conn = sqlite3.connect(mesh.DB_PATH)
        conn.executescript(BASE_SCHEMA)
        conn.commit()
        conn.close()
        self.addCleanup(mesh.stop_mesh)

    def test_create_runtime_writes_config_and_status(self):
        result = mesh.create_mesh_runtime(name="home", restart=False)
        self.assertTrue(result["mesh_id"].startswith("home-"))
        status = mesh.runtime_status()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["mesh_name"], "home")
        self.assertEqual(status["peer_count"], 0)
        self.assertFalse(status["connected"])  # no peers yet

    def test_join_enforces_single_mesh_by_leaving_current(self):
        mesh.create_mesh_runtime(name="home", restart=False)
        mesh.join_mesh_runtime("lab-bbbb2222", peers=["192.168.1.9:9874"], restart=False)
        cfg = mesh.load_config()
        self.assertEqual(cfg["mesh_id"], "lab-bbbb2222")
        self.assertEqual(cfg["peers"], ["192.168.1.9:9874"])

    def test_leave_clears_membership_but_keeps_node_id(self):
        created = mesh.create_mesh_runtime(name="home", restart=False)
        node_id = created["node_id"]
        result = mesh.leave_mesh()
        self.assertTrue(result["left"].startswith("home-"))
        cfg = mesh.load_config()
        self.assertFalse(cfg["enabled"])
        self.assertIsNone(cfg["mesh_id"])
        self.assertEqual(cfg["peers"], [])
        self.assertEqual(cfg["node_id"], node_id)  # identity preserved
        self.assertFalse(mesh.runtime_status()["enabled"])

    def test_runtime_status_shape_when_disabled(self):
        status = mesh.runtime_status()
        for key in ("available", "enabled", "connected", "peer_count",
                    "syncing", "uptime_seconds", "mean_propagation_seconds",
                    "adjacent_meshes", "active_peers"):
            self.assertIn(key, status)
        self.assertTrue(status["available"])
        self.assertFalse(status["enabled"])

    def test_start_and_stop_mesh_tracks_uptime(self):
        mesh.create_mesh_runtime(name="home", restart=False)
        self.assertTrue(mesh.start_mesh(app_version="test"))
        self.assertIsNotNone(mesh.mesh_uptime_seconds())
        self.assertTrue(mesh.runtime_status()["running"])
        self.assertTrue(mesh.stop_mesh())
        self.assertIsNone(mesh.mesh_uptime_seconds())


class TestSetListenHost(MeshTestBase):
    """Changing the listen interface must keep the advertised address coherent:
    advertise_host is what peers are told to reach us on (and half of the
    dashboard share string)."""

    # TEST-NET addresses can never be assigned to a real interface, so they
    # simulate a stale advertise from a network this machine left.
    STALE = "203.0.113.9"

    def _config(self, advertise_host, listen_host="0.0.0.0"):
        # enabled=False so set_listen_host does not spawn a live mesh server;
        # the address bookkeeping under test happens before that anyway.
        mesh.save_config(mesh.normalize_config({
            "enabled": False,
            "mesh_id": "selftest-abcd1234",
            "node_id": "node-x",
            "listen_host": listen_host,
            "listen_port": 9974,
            "advertise_host": advertise_host,
            "advertise_port": 9974,
            "peers": [],
        }))

    def _local_ip(self):
        ips = [ip for ip, _ in mesh.list_local_interfaces() if ip != "127.0.0.1"]
        if not ips:
            self.skipTest("no non-loopback local interface detected")
        return ips[0]

    def test_binding_specific_interface_updates_advertise(self):
        ip = self._local_ip()
        self._config(self.STALE)
        result = mesh.set_listen_host(ip)
        self.assertTrue(result["ok"])
        self.assertTrue(result["advertise_changed"])
        self.assertEqual(result["advertise_host"], ip)
        self.assertEqual(mesh.load_config()["advertise_host"], ip)

    def test_binding_loopback_advertises_loopback(self):
        self._config("192.168.1.10")
        result = mesh.set_listen_host("127.0.0.1")
        self.assertTrue(result["ok"])
        self.assertEqual(result["advertise_host"], "127.0.0.1")
        self.assertEqual(mesh.load_config()["advertise_host"], "127.0.0.1")

    def test_all_interfaces_keeps_advertise_that_is_still_configured(self):
        ip = self._local_ip()
        self._config(ip)
        result = mesh.set_listen_host("0.0.0.0")
        self.assertTrue(result["ok"])
        self.assertFalse(result["advertise_changed"])
        self.assertEqual(result["advertise_host"], ip)

    def test_all_interfaces_replaces_stale_advertise_ip(self):
        self._config(self.STALE)
        self.addCleanup(setattr, mesh, "detect_lan_ip", mesh.detect_lan_ip)
        mesh.detect_lan_ip = lambda: "192.0.2.77"
        result = mesh.set_listen_host("0.0.0.0")
        self.assertTrue(result["ok"])
        self.assertTrue(result["advertise_changed"])
        self.assertEqual(result["advertise_host"], "192.0.2.77")

    def test_hostname_advertise_survives_all_interfaces_binding(self):
        # A hostname is a deliberate choice we cannot re-derive; on 0.0.0.0
        # any of this machine's addresses can answer for it.
        self._config("mybox.example.com")
        result = mesh.set_listen_host("0.0.0.0")
        self.assertTrue(result["ok"])
        self.assertFalse(result["advertise_changed"])
        self.assertEqual(result["advertise_host"], "mybox.example.com")

    def test_hostname_advertise_replaced_when_interface_cannot_answer(self):
        # Bound to one interface, a hostname that does not resolve to it is
        # unreachable; the interface IP takes over.
        ip = self._local_ip()
        self._config("mybox.example.com")
        real_getaddrinfo = mesh.socket.getaddrinfo

        def _no_resolution(*args, **kwargs):
            return []

        mesh.socket.getaddrinfo = _no_resolution
        self.addCleanup(setattr, mesh.socket, "getaddrinfo", real_getaddrinfo)
        result = mesh.set_listen_host(ip)
        self.assertTrue(result["ok"])
        self.assertTrue(result["advertise_changed"])
        self.assertEqual(result["advertise_host"], ip)

    def test_invalid_host_still_rejected_and_config_untouched(self):
        self._config(self.STALE)
        result = mesh.set_listen_host("203.0.113.99")
        self.assertFalse(result["ok"])
        cfg = mesh.load_config()
        self.assertEqual(cfg["listen_host"], "0.0.0.0")
        self.assertEqual(cfg["advertise_host"], self.STALE)


class TestReachability(MeshTestBase):
    """A machine must find its peers, tell each an address that works, and say
    so when nobody can reach it."""

    MESH_ID = "home-abcd1234"
    GONE = "203.0.113.9"  # TEST-NET: never an address of this machine

    def setUp(self):
        super().setUp()
        self.addCleanup(mesh.stop_mesh)
        with mesh._db() as conn:
            conn.executescript(BASE_SCHEMA)

    def _patch(self, name, value):
        self.addCleanup(setattr, mesh, name, getattr(mesh, name))
        setattr(mesh, name, value)

    def _free_port(self) -> int:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    def _config(self, **extra) -> dict:
        cfg = mesh.normalize_config({
            "enabled": True, "mesh_id": self.MESH_ID, "listen_host": "127.0.0.1",
            "node_id": common.machine_identity()["machine_id"], "max_retries": 0,
            "listen_port": self._free_port(), "sync_interval_seconds": 1, **extra})
        mesh.save_config(cfg)
        return cfg

    def _wait_for(self, condition, what: str):
        deadline = time.monotonic() + 20
        while not condition():
            self.assertLess(time.monotonic(), deadline, f"timed out waiting for {what}")
            time.sleep(0.05)

    # -- the address given to peers

    def test_address_given_to_a_peer(self):
        self._patch("detect_lan_ip", lambda towards="": {"10.0.0.7": "10.0.0.2"}.get(
            towards, "127.0.0.1" if towards == "127.0.0.1" else "192.168.1.2"))
        self._patch("_is_local_address", lambda ip: ip != self.GONE)
        lan, other, same_host = "192.168.1.9:9874", "10.0.0.7:9874", "127.0.0.1:9875"
        for cfg, peer, expected in (
            ({}, None, "192.168.1.2:9874"),
            ({}, lan, "192.168.1.2:9874"),
            ({}, other, "10.0.0.2:9874"),                       # our address on its network
            ({"advertise_host": self.GONE}, lan, "192.168.1.2:9874"),  # from another network
            ({"advertise_host": self.GONE, "advertise_fixed": True}, lan, f"{self.GONE}:9874"),
            ({"advertise_host": "desk.local"}, lan, "desk.local:9874"),
            ({"listen_host": "192.168.1.3"}, other, "192.168.1.3:9874"),
            ({"listen_host": self.GONE, "advertise_host": self.GONE}, lan, None),
            ({"listen_host": "127.0.0.1", "advertise_host": "127.0.0.1"}, lan, None),
            ({"listen_host": "127.0.0.1", "advertise_host": "desk.local"}, lan, None),
            ({"listen_host": "127.0.0.1"}, None, None),
            ({"listen_host": "127.0.0.1"}, same_host, "127.0.0.1:9874"),
            ({"advertise_host": "localhost"}, lan, None),
            ({}, same_host, "127.0.0.1:9874"),
        ):
            with self.subTest(cfg=cfg, peer=peer):
                self.assertEqual(mesh._own_address(cfg, peer), expected)

    def test_loopback_only_gives_peers_no_address(self):
        sent = {}
        self._patch("_post_json", lambda peer, path, body, timeout=0: sent.update({peer: body}))
        cfg = self._config(advertise_host="127.0.0.1", peers=["192.168.1.9:9874"])
        mesh._announce(cfg, mesh._PeerRegistry(cfg))
        self.assertIsNone(sent["192.168.1.9:9874"]["advertise"])
        self.assertIsNone(mesh.runtime_status()["advertise"])

    def test_peer_accepts_an_announcement_without_an_address(self):
        cfg = self._config()
        self.assertTrue(mesh.start_mesh("test"))
        answer = mesh._post_json(f"127.0.0.1:{cfg['listen_port']}", "/mesh/announce",
                                 {"mesh_id": self.MESH_ID, "node_id": "other", "advertise": None})
        self.assertEqual(answer, {"ok": True})
        self.assertEqual(mesh.load_config()["peers"], [])

    # -- listening

    def test_missing_listen_address_is_reported(self):
        self._config(listen_host=self.GONE)
        self.assertFalse(mesh.start_mesh("test"))
        status = mesh.runtime_status()
        self.assertFalse(status["running"])
        self.assertEqual(status["listen_problem"]["reason"], "address_gone")
        self.assertEqual(status["listen_problem"]["host"], self.GONE)
        self.assertTrue(mesh.stop_mesh())
        self.assertIsNone(mesh.runtime_status()["listen_problem"])

    def test_listen_address_that_disappears_later_is_reported(self):
        self._config()
        self.assertTrue(mesh.start_mesh("test"))
        self.assertIsNone(mesh.runtime_status()["listen_problem"])
        self._patch("_is_local_address", lambda ip: False)
        self.assertEqual(mesh.runtime_status()["listen_problem"]["reason"], "address_gone")

    def test_occupied_port_is_reported_and_taken_once_free(self):
        cfg = self._config()
        other = socket.socket()
        self.addCleanup(other.close)
        other.bind(("127.0.0.1", cfg["listen_port"]))
        other.listen()
        self.assertFalse(mesh.start_mesh("test"))
        self.assertEqual(mesh.runtime_status()["listen_problem"]["reason"], "port_in_use")
        other.close()
        self._wait_for(lambda: mesh.runtime_status()["running"], "the port")
        self.assertIsNone(mesh.runtime_status()["listen_problem"])
        self.assertIsNotNone(mesh.probe_node("127.0.0.1", cfg["listen_port"], 5, self.MESH_ID))

    # -- finding peers

    def test_joining_with_only_the_mesh_id_finds_peers_and_syncs(self):
        port = self._free_port()
        peer_db = self.tmp / "peer.db"
        seed_db(peer_db, "nodeA", ["sess-a"])
        cfg = {"enabled": True, "mesh_id": self.MESH_ID, "node_id": "nodeA", "peers": []}
        peers_of_a = mesh._PeerRegistry(cfg)
        peers_of_a._save = lambda: None  # the config file here is the joining machine's
        server = mesh._ThreadingHTTPServer(
            ("127.0.0.2", port), mesh._make_mesh_handler(cfg, peers_of_a, "test", peer_db))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self._patch("list_local_subnets", lambda: ["127.0.0.0/30"])
        self._patch("DISCOVERY_TIMEOUT", 5)

        mesh.save_config({"listen_host": "127.0.0.1", "sync_interval_seconds": 1})
        mesh.join_mesh(self.MESH_ID, port)
        self.assertTrue(mesh.runtime_status()["searching_for_peers"])
        self.assertTrue(mesh.start_mesh("test"))
        self._wait_for(lambda: turn_sessions(mesh.DB_PATH) == {"sess-a"}, "the peer's usage")
        self.assertEqual(mesh.load_config()["peers"], [f"127.0.0.2:{port}"])
        self.assertFalse(mesh.runtime_status()["searching_for_peers"])
        # The peer had no address of ours either; it learned one from us.
        self._wait_for(lambda: peers_of_a.all() == [f"127.0.0.1:{port}"], "the announcement")

    def test_only_a_join_without_an_address_searches(self):
        scans = []
        self._patch("discover_meshes", lambda **kw: scans.append(kw) or {"meshes": []})
        self._patch("PEER_SEARCH_SECONDS", 1000)
        self._patch("_announce", lambda *args: None)
        rounds = threading.Semaphore(0)
        self._patch("sync_round", lambda *args: rounds.release())
        for start, expected in (
            (lambda: mesh.enable_new_mesh("home"), 0),
            (lambda: mesh.join_mesh("lab-abcd1234", peers=["192.168.1.9:9874"]), 0),
            (lambda: mesh.join_mesh("den-abcd1234"), 1),  # once, then it waits
        ):
            start()
            self._config(**{k: v for k, v in mesh.load_config().items()
                            if k in ("mesh_id", "peers", "find_peers")})
            mesh.start_mesh("test")
            for _ in range(2):
                self.assertTrue(rounds.acquire(timeout=20))
            mesh.stop_mesh()
            self.assertEqual(len(scans), expected)

    def test_another_meshs_peers_are_not_carried_over(self):
        mesh.join_mesh("lab-abcd1234", peers=["192.168.1.9:9874"])
        mesh.join_mesh("den-abcd1234", peers=["192.168.1.8:9874"])
        self.assertEqual(mesh.load_config()["peers"], ["192.168.1.8:9874"])

    def test_machine_from_an_early_release_is_recognized(self):
        # It has to be found to be named in the version warning.
        self._patch("_get_json", lambda *a, **kw: {"ok": True, "mesh_id": self.MESH_ID})
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen()
            port = sock.getsockname()[1]
            self.assertTrue(mesh.probe_discovery("127.0.0.1", port, 5, self.MESH_ID)["mesh_id_match"])
            self.assertFalse(mesh.probe_discovery("127.0.0.1", port, 5, "x-00000000")["mesh_id_match"])

    # -- remembered peers

    def test_old_address_of_a_machine_that_moved_is_forgotten(self):
        cfg = self._config(peers=["192.168.1.9:9874", "desk.local:9874", "192.168.1.7:9874"])
        registry = mesh._PeerRegistry(cfg)
        registry.note_active({"192.168.1.9:9874": "desk", "desk.local:9874": "desk",
                              "192.168.1.7:9874": "laptop"})
        self.assertEqual(len(registry.all()), 3)
        # After a restart the desktop answers elsewhere; the laptop is just off.
        registry = mesh._PeerRegistry(mesh.load_config())
        registry.add("192.168.1.50:9874")
        registry.note_active({"192.168.1.50:9874": "desk"})
        expected = ["192.168.1.50:9874", "192.168.1.7:9874", "desk.local:9874"]
        self.assertEqual(registry.all(), expected)
        self.assertEqual(mesh.load_config()["peers"], expected)

    def test_a_sync_that_ends_late_does_not_undo_leaving(self):
        registry = mesh._PeerRegistry(self._config(peers=["192.168.1.9:9874"]))
        mesh.leave_mesh()
        left = mesh.load_config()
        registry.add("192.168.1.8:9874")
        registry.note_active({"192.168.1.8:9874": "desk"})
        self.assertEqual(mesh.load_config(), left)
        self.assertFalse(left["enabled"])


class TestSelfTest(MeshTestBase):
    """The mesh self-test simulation must pass inside the test suite too."""

    def test_two_node_simulation_passes(self):
        report = mesh.run_self_test()
        failures = [c for c in report["checks"] if not c["ok"]]
        self.assertTrue(report["checks"], "self-test produced no checks")
        self.assertEqual(
            failures, [],
            "self-test check(s) failed: "
            + "; ".join(f"{c['name']}: {c['detail']}" for c in failures),
        )
        self.assertTrue(report["ok"])
        self.assertEqual(report["passed"], report["total"])

    def test_self_test_restores_module_globals(self):
        mesh.save_config({"enabled": True, "mesh_id": "home-abcd1234", "node_id": "real",
                          "peers": ["192.168.1.9:9874"]})
        config = mesh.CONFIG_PATH.read_bytes()
        before = (mesh.DB_PATH, mesh.LOG_PATH, mesh.CONFIG_PATH)
        mesh.run_self_test()
        self.assertEqual((mesh.DB_PATH, mesh.LOG_PATH, mesh.CONFIG_PATH), before)
        self.assertEqual(mesh.CONFIG_PATH.read_bytes(), config)
        # And it must not have created anything in the real ~/.claude dir.
        self.assertFalse(mesh.DB_PATH.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
