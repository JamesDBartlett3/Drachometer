#!/usr/bin/env python3
"""Mesh replication for drachometer (phase 1).

Append-only, event-sourced replication for trusted LAN/VM networks. Every
recorded turn emits an immutable event into an ``oplog`` table, keyed by a
*content hash* so applying the same event any number of times is a no-op. Nodes
gossip over plain stdlib HTTP using pull-based anti-entropy (compare per-origin
digests, fetch the events you are missing): no broker, no third-party
dependencies. Every round, each node also re-announces itself to every peer it
knows (a heartbeat) and, once a peer has been unreachable for a few rounds,
rescans the subnet it used to live on -- together these recover a peer whose
address changed, whichever side can still reach the other.

What travels: turns (with the machine they ran on and a count per tool), each
machine's hourly totals, and machine names. Totals survive retention purges, so
all-time numbers agree on every node however long each one keeps its detail.
Tool inputs and outputs never leave the machine that produced them.

Versions: nodes only sync when they run exactly the same release. Each request
carries the sender's version, a missing one counts as incompatible, and the
dashboard names the machines that need updating.

Threat model: the LAN is assumed to be physically secure, with no untrusted
endpoints allowed to connect to it. There is no authentication and no TLS, so
never expose mesh ports to the internet or run a mesh on a shared network.

The mesh identifier (``<name>-<8 hex>``) is for identification and routing, not
security. Endpoints require it so that several meshes can run on one subnet
without corrupting each other's databases. It is not a secret and is sent in
plain text; do not add code that relies on it to keep anyone out.

This file is both an importable library (the hook and the dashboard server import
it) and a CLI for setup and maintenance::

    python drachometer_mesh.py init  --name home [--port 9874] [--advertise HOST]
    python drachometer_mesh.py join  MESH_ID --peer HOST:PORT [--peer HOST:PORT ...]
    python drachometer_mesh.py import OTHER.db [--as LABEL]
    python drachometer_mesh.py status
    python drachometer_mesh.py self-test [--json]
    python drachometer_mesh.py disable

Because identity is content-addressed and each Claude Code session runs on a
single machine (so ``session_id`` partitions writes by node), merging the
histories of two independently-created clients is just the union of their
oplogs -- no conflicts, idempotent on replay. ``join`` merges over the network;
``import`` merges an offline database file.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import ipaddress
import itertools
import json
import os
import platform
import re
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from socketserver import ThreadingMixIn

# Shared pricing/model inference/schema helpers (same install directory).
import drachometer_common as common
from drachometer_common import (  # noqa: F401  (re-exported for hook/installer/tests)
    MODEL_TIER_PRICING,
    ensure_model_row,
    infer_model_attributes,
    is_synthetic_session,
)

CLAUDE_DIR = Path.home() / ".claude"
DB_PATH = CLAUDE_DIR / "drachometer.db"
CONFIG_PATH = CLAUDE_DIR / "drachometer-mesh.json"
LOG_PATH = CLAUDE_DIR / "drachometer-mesh.log"

SCHEMA_VERSION = 2          # replication payload/protocol version (handshake-checked)
VERSION_HEADER = "X-Drachometer-Version"
DEFAULT_PORT = 9874
DEFAULT_SYNC_INTERVAL = 15  # seconds between gossip rounds
FETCH_BATCH = 200           # max event ids fetched per request
TOTALS_BATCH = 500          # max hourly totals fetched per request
DEFAULT_LOG_LEVEL = "info"
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF_SECONDS = 2.0
DEFAULT_RETENTION_DAYS = 0
DEFAULT_RETENTION_KEEP_PER_ORIGIN = 50
DEFAULT_COMPRESS_PAYLOADS = True

# Local mesh discovery / runtime dashboard-control defaults.
DISCOVERY_TIMEOUT = 0.35        # per-host probe timeout (seconds)
DISCOVERY_MAX_WORKERS = 128     # concurrent probes during a subnet scan
DISCOVERY_MAX_HOSTS = 4096      # safety cap on total hosts scanned per request
PROPAGATION_WINDOW = 15         # rolling window of records for mean propagation time
PEER_ACTIVE_TTL = 45            # seconds a peer stays "active" after last successful contact
PEER_FAIL_THRESHOLD = 3         # consecutive sync failures before a peer is "dark"
REDISCOVERY_COOLDOWN_SECONDS = 300  # min gap between rediscovery scans for the same dark peer
PEER_SEARCH_SECONDS = 60        # first gap between scans for a mesh joined without an address
PEER_SEARCH_MAX_SECONDS = 3600  # the gap doubles up to this
REFUSED_PEER_TTL = 600          # seconds a refused peer stays in the warning after last contact

# Serializes oplog application *within* this process; WAL + busy_timeout handle
# cross-process contention (the hook writes from a separate process).
_APPLY_LOCK = threading.Lock()
_METRICS_LOCK = threading.Lock()
_METRICS = {
    "dedupes": 0,
    "conflicts": 0,
    "rejected": 0,
    "failed_events": 0,
    "failed_sync_attempts": 0,
    "last_sync_at": None,
    "last_sync_peer": None,
    "last_sync_applied": 0,
    "last_sync_latency_ms": 0.0,
}

_LOG_LEVEL_CACHE: tuple[int | None, int | None, str] | None = None


# --------------------------------------------------------------------------- #
# Runtime state (dashboard-controlled mesh: live status, uptime, propagation)
# --------------------------------------------------------------------------- #
_RUNTIME_LOCK = threading.RLock()
_RUNTIME: dict = {
    "server": None,             # the live _ThreadingHTTPServer, if any
    "stop_event": None,         # threading.Event used to stop the gossip daemon
    "listen_problem": None,     # why the server is not accepting connections
    "app_version": common.APP_VERSION,
    "refused_peers": {},        # node_id or address -> why we do not sync with it
    "started_at": None,         # epoch seconds when the current mesh came up
    "syncing": False,           # True while a gossip round is in flight
    "last_sync_ok": None,       # bool | None -- outcome of the most recent round
    "last_sync_at": None,       # ISO timestamp of the most recent round
    "active_peers": {},         # advertise-addr -> {"last_seen": epoch, "node_id": str}
    "prop_seconds": deque(maxlen=PROPAGATION_WINDOW),  # recent propagation times
    "prop_recorded": set(),     # event_ids already counted toward propagation
    "last_scan": None,          # cached discover_meshes() result
    "peer_fail_counts": {},     # peer -> consecutive sync failures
    "peer_last_rediscovery": {},  # peer -> epoch of last rediscovery attempt
}


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
def _config_log_level(cfg: dict | None) -> str:
    level = (cfg or {}).get("log_level") or DEFAULT_LOG_LEVEL
    return str(level).lower()


def _cached_log_level() -> str:
    global _LOG_LEVEL_CACHE
    try:
        stat = CONFIG_PATH.stat()
    except OSError:
        return DEFAULT_LOG_LEVEL
    cache_key = (stat.st_mtime_ns, stat.st_size)
    if _LOG_LEVEL_CACHE is not None and _LOG_LEVEL_CACHE[0] == cache_key[0] and _LOG_LEVEL_CACHE[1] == cache_key[1]:
        return _LOG_LEVEL_CACHE[2]
    cfg = load_config()
    level = _config_log_level(cfg)
    _LOG_LEVEL_CACHE = (cache_key[0], cache_key[1], level)
    return level


def _should_log(level: str, cfg: dict | None = None) -> bool:
    order = {"debug": 0, "info": 1, "warning": 2, "error": 3}
    current = order.get(_config_log_level(cfg), 1) if cfg is not None else order.get(_cached_log_level(), 1)
    return order.get(level.lower(), 1) >= current


def log(message: str, level: str = "info", **fields) -> None:
    if not _should_log(level):
        return
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level.lower(),
        "message": message,
    }
    entry.update(fields)
    line = json.dumps(entry, sort_keys=True, ensure_ascii=False)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def normalize_config(cfg: dict | None) -> dict | None:
    if not isinstance(cfg, dict):
        return None
    normalized = dict(cfg)
    normalized.setdefault("enabled", False)
    normalized.setdefault("mesh_id", None)
    normalized.setdefault("node_id", None)
    normalized["schema_version"] = SCHEMA_VERSION  # a property of the code, not a setting
    normalized.setdefault("listen_host", "0.0.0.0")
    normalized.setdefault("listen_port", DEFAULT_PORT)
    normalized.setdefault("advertise_host", None)
    normalized.setdefault("advertise_port", DEFAULT_PORT)
    normalized.setdefault("peers", [])
    normalized.setdefault("sync_interval_seconds", DEFAULT_SYNC_INTERVAL)
    normalized.setdefault("log_level", DEFAULT_LOG_LEVEL)
    normalized.setdefault("max_retries", DEFAULT_MAX_RETRIES)
    normalized.setdefault("retry_backoff_seconds", DEFAULT_RETRY_BACKOFF_SECONDS)
    normalized.setdefault("retention_days", DEFAULT_RETENTION_DAYS)
    normalized.setdefault("retention_keep_per_origin", DEFAULT_RETENTION_KEEP_PER_ORIGIN)
    normalized.setdefault("compress_payloads", DEFAULT_COMPRESS_PAYLOADS)
    if not isinstance(normalized.get("peers"), list):
        normalized["peers"] = []
    return normalized


def load_config() -> dict | None:
    try:
        return normalize_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig")))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


_CONFIG_LOCK = threading.RLock()  # held from reading the file to writing it back


def save_config(cfg: dict) -> None:
    payload = normalize_config(cfg)
    if payload is None:
        return
    common.write_json_atomic(CONFIG_PATH, payload, backup=False)


def is_enabled() -> bool:
    cfg = load_config()
    return bool(cfg and cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id"))


def make_mesh_id(name: str) -> str:
    """``<sanitized-name>-<8 hex>`` -- a human label plus an 8-char GUID suffix."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "mesh").strip().lower()).strip("-") or "mesh"
    return f"{slug}-{uuid.uuid4().hex[:8]}"


def detect_lan_ip(towards: str = "203.0.113.1") -> str:
    """This machine's IPv4 on the network that leads to ``towards`` (by default
    TEST-NET-3, so the primary network). Best effort; no packets are sent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((towards, 9))  # routing lookup only
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# --------------------------------------------------------------------------- #
# Database helpers
# --------------------------------------------------------------------------- #
def connect(db_path: Path | None = None) -> sqlite3.Connection:
    # Resolve DB_PATH at call time (not as a default arg) so the module global
    # can be redirected, e.g. by tests.
    conn = sqlite3.connect(db_path or DB_PATH, timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _db(db_path: Path | None = None):
    """Open a connection that is *actually closed* on exit.

    ``with sqlite3.connect(...) as conn`` only manages a transaction and leaves
    the connection open -- a leak (and a Windows file lock) in the long-lived
    server. This commits on success and always closes.
    """
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


OPLOG_SCHEMA = """
CREATE TABLE IF NOT EXISTS oplog (
    event_id    TEXT    PRIMARY KEY,
    origin_node TEXT    NOT NULL,
    lamport     INTEGER NOT NULL,
    created_at  TEXT    NOT NULL,
    entity      TEXT    NOT NULL,
    op          TEXT    NOT NULL DEFAULT 'upsert',
    payload     TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oplog_origin_lamport ON oplog(origin_node, lamport);
CREATE INDEX IF NOT EXISTS idx_oplog_lamport        ON oplog(lamport);
CREATE TABLE IF NOT EXISTS mesh_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
-- Ids of events compact_oplog() deleted, so sync does not pull them back.
CREATE TABLE IF NOT EXISTS oplog_compacted (
    event_id    TEXT PRIMARY KEY,
    origin_node TEXT NOT NULL,
    created_at  TEXT NOT NULL
) WITHOUT ROWID;
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the oplog, mesh metadata, and the tool_calls.uid identity if absent."""
    conn.executescript(OPLOG_SCHEMA)
    common.ensure_machine_schema(conn)
    common.set_meta(conn, "schema_version", str(SCHEMA_VERSION))
    has_tool_calls = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tool_calls'"
    ).fetchone()
    if has_tool_calls:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(tool_calls)")]
        if "uid" not in cols:
            conn.execute("ALTER TABLE tool_calls ADD COLUMN uid TEXT")
        conn.execute(
            "UPDATE tool_calls SET uid = lower(hex(randomblob(16))) "
            "WHERE uid IS NULL OR uid = ''"
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_calls_uid ON tool_calls(uid)"
        )
    conn.commit()


def _record_metric(name: str, value: int = 1) -> None:
    with _METRICS_LOCK:
        _METRICS[name] = int(_METRICS.get(name, 0)) + value


def reset_metrics() -> None:
    with _METRICS_LOCK:
        _METRICS.update({
            "dedupes": 0,
            "conflicts": 0,
            "rejected": 0,
            "failed_events": 0,
            "failed_sync_attempts": 0,
            "last_sync_at": None,
            "last_sync_peer": None,
            "last_sync_applied": 0,
            "last_sync_latency_ms": 0.0,
        })


def collect_health_metrics(cfg: dict | None = None, db_path: Path | None = None) -> dict:
    cfg = normalize_config(cfg or load_config() or {}) or {}
    peers = cfg.get("peers") or []
    reachable = incompatible = 0
    mesh_id = cfg.get("mesh_id")
    for peer in peers:
        if not mesh_id:
            continue
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", mesh_id), timeout=1.0)
        except Exception:
            continue
        if hello.get("ok") and not _same_version(hello):
            incompatible += 1
        elif hello.get("ok"):
            reachable += 1
    with _db(db_path) as conn:
        ensure_schema(conn)
        counts = local_origin_counts(conn)
    with _METRICS_LOCK:
        metrics = dict(_METRICS)
    metrics["peer_reachability"] = {"reachable": reachable, "total": len(peers)}
    metrics["incompatible_peers"] = incompatible
    metrics["oplog_event_count"] = sum(counts.values())
    metrics["oplog_origin_count"] = len(counts)
    metrics["schema_version"] = SCHEMA_VERSION
    metrics["retention_days"] = cfg.get("retention_days", DEFAULT_RETENTION_DAYS)
    metrics["retention_keep_per_origin"] = cfg.get("retention_keep_per_origin", DEFAULT_RETENTION_KEEP_PER_ORIGIN)
    metrics["compression_enabled"] = bool(cfg.get("compress_payloads", DEFAULT_COMPRESS_PAYLOADS))
    if metrics.get("last_sync_at"):
        metrics["replication_lag_seconds"] = int(
            (datetime.now(timezone.utc) - datetime.fromisoformat(str(metrics["last_sync_at"]))).total_seconds()
        )
    else:
        metrics["replication_lag_seconds"] = None
    metrics["dedupe_rate"] = round(
        metrics["dedupes"] / max(1, metrics["oplog_event_count"]), 3
    ) if metrics.get("oplog_event_count") else 0.0
    metrics["conflict_rate"] = round(
        metrics["conflicts"] / max(1, metrics["oplog_event_count"]), 3
    ) if metrics.get("oplog_event_count") else 0.0
    metrics["alert"] = "ok"
    if incompatible:
        metrics["alert"] = "peers run a different version"
    elif metrics["failed_sync_attempts"]:
        metrics["alert"] = "sync failures detected"
    elif metrics["peer_reachability"]["total"] and metrics["peer_reachability"]["reachable"] < metrics["peer_reachability"]["total"]:
        metrics["alert"] = "unreachable peers"
    elif not peers:
        metrics["alert"] = "no peers configured"
    return metrics


# --------------------------------------------------------------------------- #
# Model dimension: inference, pricing, and row creation live in
# drachometer_common so the hook, installer, and mesh can never drift apart.
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Event identity and emission
# --------------------------------------------------------------------------- #
def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def event_id_for(entity: str, canonical_payload: str) -> str:
    digest = hashlib.sha256(f"{entity}\x00{canonical_payload}".encode("utf-8"))
    return digest.hexdigest()[:40]


def _next_lamport(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(lamport) FROM oplog").fetchone()
    return (row[0] or 0) + 1


def emit_event(conn: sqlite3.Connection, origin_node: str, entity: str, payload: dict) -> str:
    """Record a locally-originated change as an immutable oplog event.

    Content-addressed: re-emitting identical content is a harmless no-op, so
    callers never need to deduplicate. Does not commit (the caller owns the
    transaction so the base-table write and its event are atomic).
    ``created_at`` is when the usage happened, so an event and the turn it
    describes age out together on every node.
    """
    canonical = _canonical(payload)
    eid = event_id_for(entity, canonical)
    conn.execute(
        """INSERT OR IGNORE INTO oplog
               (event_id, origin_node, lamport, created_at, entity, op, payload)
           VALUES (?, ?, ?, ?, ?, 'upsert', ?)""",
        (eid, origin_node, _next_lamport(conn),
         payload.get("recorded_at") or datetime.now(timezone.utc).isoformat(),
         entity, canonical),
    )
    return eid


def turn_payload(row: dict) -> dict:
    """Logical, node-independent representation of a turn (model_key, not model_id)."""
    return {
        "session_id": row.get("session_id"),
        "turn_id": row.get("turn_id"),
        "recorded_at": row.get("recorded_at"),
        "stop_reason": row.get("stop_reason"),
        "input_tokens": row.get("input_tokens") or 0,
        "output_tokens": row.get("output_tokens") or 0,
        "cache_read_tokens": row.get("cache_read_tokens") or 0,
        "cache_creation_tokens": row.get("cache_creation_tokens") or 0,
        "cwd": row.get("cwd"),
        "git_branch": row.get("git_branch"),
        "model_key": row.get("model_key"),
        "machine_id": row.get("machine_id"),
        "tool_counts": row.get("tool_counts") or "{}",
        "session_start": 1 if row.get("session_start") else 0,
    }


# --------------------------------------------------------------------------- #
# Event application (idempotent projection into base tables)
# --------------------------------------------------------------------------- #
def _turn_rank(p: dict) -> tuple:
    """Order competing versions of one turn the same way on every node: the
    latest recording wins, then the one that counted more usage."""
    tokens = sum(p[k] for k in ("input_tokens", "output_tokens", "cache_read_tokens",
                                "cache_creation_tokens"))
    calls = sum(common.decode_tool_counts(p["tool_counts"]).values())
    return (p["recorded_at"] or "", bool(p["machine_id"]), tokens, calls, _canonical(p))


_TURN_QUERY = """
    SELECT t.session_id, t.turn_id, t.recorded_at, t.stop_reason,
           t.input_tokens, t.output_tokens, t.cache_read_tokens,
           t.cache_creation_tokens, t.cwd, t.git_branch, t.machine_id,
           t.tool_counts, t.session_start, m.model_key
    FROM turns t LEFT JOIN models m ON t.model_id = m.id"""


def _turn_rows(conn: sqlite3.Connection, where: str = "", params: tuple = ()) -> list[dict]:
    cur = conn.execute(f"{_TURN_QUERY} {where}", params)
    names = [c[0] for c in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def _project_turn(conn: sqlite3.Connection, p: dict) -> bool:
    if is_synthetic_session(p.get("session_id")):
        return False
    p = turn_payload(p)
    held = _turn_rows(conn, "WHERE t.session_id = ? AND t.turn_id = ?",
                      (p["session_id"], p["turn_id"]))
    if held:
        ours = turn_payload(held[0])
        if _turn_rank(ours) >= _turn_rank(p):
            if ours["recorded_at"] > p["recorded_at"]:
                _record_metric("conflicts")
                log(
                    "turn conflict suppressed by deterministic LWW rule",
                    level="warning",
                    event="conflict",
                    entity="turn",
                    session_id=p["session_id"],
                    turn_id=p["turn_id"],
                )
            return False
    conn.execute(
        """INSERT INTO turns (
               session_id, turn_id, recorded_at, stop_reason,
               input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
               cwd, git_branch, model_id, machine_id, tool_counts, session_start
           ) VALUES (
               :session_id, :turn_id, :recorded_at, :stop_reason,
               :input_tokens, :output_tokens, :cache_read_tokens, :cache_creation_tokens,
               :cwd, :git_branch, :model_id, :machine_id, :tool_counts, :session_start
           )
           ON CONFLICT(session_id, turn_id) DO UPDATE SET
               recorded_at           = excluded.recorded_at,
               stop_reason           = excluded.stop_reason,
               input_tokens          = excluded.input_tokens,
               output_tokens         = excluded.output_tokens,
               cache_read_tokens     = excluded.cache_read_tokens,
               cache_creation_tokens = excluded.cache_creation_tokens,
               cwd                   = excluded.cwd,
               git_branch            = excluded.git_branch,
               model_id              = excluded.model_id,
               machine_id            = excluded.machine_id,
               tool_counts           = excluded.tool_counts,
               session_start         = excluded.session_start""",
        {**p, "model_id": ensure_model_row(conn, p["model_key"])},
    )
    return True


def _reject_event(ev, reason: str) -> bool:
    _record_metric("rejected")
    log(
        f"event rejected: {reason}",
        level="warning",
        event="event_rejected",
        entity=ev.get("entity") if isinstance(ev, dict) else None,
        event_id=ev.get("event_id") if isinstance(ev, dict) else None,
        origin_node=ev.get("origin_node") if isinstance(ev, dict) else None,
    )
    return False


# String keys an event of each entity must carry. Anything else only needs to be
# a JSON scalar to be storable. Entities not listed here are refused.
_PAYLOAD_REQUIRED_STR: dict[str, set[str]] = {
    "turn": {"session_id", "turn_id", "recorded_at", "machine_id"},
}
_PAYLOAD_COUNTS = ("input_tokens", "output_tokens", "cache_read_tokens",
                   "cache_creation_tokens", "session_start")
_SCALAR_TYPES = (str, int, float, bool)


def _is_count(value: object) -> bool:
    """A whole number that SQLite, JSON and JavaScript all store exactly.
    SQLite would also accept text in a number column, and pass it on."""
    return type(value) is int and 0 <= value < 2 ** 53


def _payload_is_well_typed(entity: str, payload: dict) -> bool:
    """Cheap structural check before the oplog insert.

    A hash-valid event can still carry wrong-typed payload fields (a buggy or
    version-mismatched peer): a dict/list/None where the projection expects a
    string raises deep inside the sqlite write and used to roll back the whole
    sync batch. Scalars-only, plus the NOT NULL string keys ``entity`` needs
    and whole numbers wherever something is counted.
    """
    if not all(isinstance(payload.get(key), str) for key in _PAYLOAD_REQUIRED_STR[entity]):
        return False
    if not all(_is_count(payload.get(key, 0)) for key in _PAYLOAD_COUNTS):
        return False
    if "tool_counts" in payload:
        if not isinstance(payload["tool_counts"], str):
            return False
        try:
            parsed = json.loads(payload["tool_counts"])
        except (ValueError, TypeError):
            return False
        if not isinstance(parsed, dict):
            return False
        if any(not isinstance(k, str) or len(k) > 256
               or type(v) is not int or v <= 0 or v >= 2 ** 53
               for k, v in parsed.items()):
            return False
    return all(
        isinstance(value, _SCALAR_TYPES) or value is None
        for value in payload.values()
    )


def apply_event(conn: sqlite3.Connection, ev: dict, purged_before: str | None = None) -> bool:
    """Store a (possibly remote) event and project it. Returns True if new.

    Idempotent: the oplog primary key drops duplicates, so a replayed or
    re-gossiped event is silently ignored. So is usage from before
    ``purged_before``, which this machine has chosen not to keep.

    An event is stored together with its effect on ``turns`` or not at all: if
    the projection fails, the error is raised and the event stays missing here,
    so a later sync asks for it again.

    Incoming events are never trusted verbatim: ``event_id`` must equal the
    content hash of the payload it claims to carry, and the envelope fields
    must be well-typed. A peer that cannot prove an event's content-addressed
    identity does not get to insert it (a forged id would break the dedupe
    invariant the whole replication design rests on, and a spoofable
    ``origin_node`` would let one node fabricate another's usage history).
    """
    if not isinstance(ev, dict):
        return _reject_event(ev, "event is not an object")
    try:
        payload = ev["payload"] if isinstance(ev["payload"], dict) else json.loads(ev["payload"])
        lamport = int(ev["lamport"])
        entity = str(ev["entity"])
        origin_node = str(ev["origin_node"] or "")
        created_at = str(ev["created_at"])
        event_id = str(ev.get("event_id") or "")
    except (KeyError, TypeError, ValueError, OverflowError):
        return _reject_event(ev, "malformed envelope")
    if not _is_count(lamport):
        # Our own next event gets the highest clock plus one.
        return _reject_event(ev, "lamport clock out of range")
    if not isinstance(payload, dict):
        # The payload JSON string can decode to any JSON value; a non-dict
        # would raise AttributeError in the well-typed check below and (in
        # sync_with_peer) roll back and crash-loop the whole batch.
        return _reject_event(ev, "payload is not an object")
    op = ev.get("op", "upsert")
    if not isinstance(op, str):
        # op sits outside the content hash (line below) and is bound into the
        # oplog INSERT; a dict/list/None op would raise mid-batch there and
        # crash-loop sync with the sending peer. None would also violate the
        # oplog's NOT NULL.
        return _reject_event(ev, "op must be a string")
    if not origin_node:
        return _reject_event(ev, "missing origin_node")
    if event_id != event_id_for(entity, _canonical(payload)):
        return _reject_event(ev, "event_id does not match payload hash")
    if entity not in _PAYLOAD_REQUIRED_STR:
        return _reject_event(ev, "unknown entity")
    if not _payload_is_well_typed(entity, payload):
        return _reject_event(ev, "payload field types invalid")
    if payload["machine_id"] != origin_node:
        return _reject_event(ev, "origin_node is not the machine that recorded the turn")
    if purged_before and payload["recorded_at"] < purged_before:
        return False
    conn.execute("SAVEPOINT event")
    try:
        is_new = conn.execute(
            """INSERT OR IGNORE INTO oplog
                   (event_id, origin_node, lamport, created_at, entity, op, payload)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (event_id, origin_node, lamport, created_at, entity, op, _canonical(payload)),
        ).rowcount > 0
        projected = is_new and _project_turn(conn, payload)
        conn.execute("RELEASE event")
    except Exception as exc:
        conn.execute("ROLLBACK TO event")
        conn.execute("RELEASE event")
        _record_metric("failed_events")
        log(
            "event not stored: its projection failed",
            level="warning",
            event="projection_error",
            entity=entity,
            event_id=event_id,
            error=str(exc),
        )
        raise
    if not is_new:
        _record_metric("dedupes")
        log(
            "event duplicate suppressed",
            level="debug",
            event="dedupe",
            entity=ev.get("entity"),
            event_id=ev.get("event_id"),
        )
        return False
    if not projected:
        log(
            "event applied without projection change",
            level="debug",
            event="projection_skip",
            entity=ev.get("entity"),
            event_id=ev.get("event_id"),
        )
    return projected


def local_origin_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        origin: count
        for origin, count in conn.execute(
            "SELECT origin_node, COUNT(*) FROM oplog GROUP BY origin_node"
        )
    }


_FINGERPRINTS: dict[str, tuple[tuple, dict[str, str]]] = {}  # database path -> (state, result)


def origin_fingerprints(conn: sqlite3.Connection) -> dict[str, str]:
    """Hash of the exact set of event ids held for each origin.

    Counts cannot say whether a peer has something we lack once either side
    deletes events (retention, compaction): the counts drop, or stay equal
    while the contents differ. Equal fingerprints mean equal sets.

    Every request and every sync needs them, and hashing a long history takes
    half a second, so they are kept until the oplog changes.
    """
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    state = (*conn.execute("SELECT COUNT(*), MAX(rowid), TOTAL(lamport) FROM oplog").fetchone(),
             conn.execute("SELECT event_id FROM oplog ORDER BY rowid DESC LIMIT 1").fetchone())
    held = _FINGERPRINTS.get(path)
    if path and held and held[0] == state:
        return held[1]
    digests: dict = {}
    for origin, event_id in conn.execute(
        "SELECT origin_node, event_id FROM oplog ORDER BY event_id"
    ):
        digests.setdefault(origin, hashlib.sha256()).update(f"{event_id}\n".encode("utf-8"))
    fingerprints = {origin: digest.hexdigest() for origin, digest in digests.items()}
    _FINGERPRINTS[path] = (state, fingerprints)
    return fingerprints


# (db, peer, origin) -> (peer's fingerprint, our fingerprint) as of the last
# pass that found nothing to pull. Sets that differ for good (one side purged)
# then cost one comparison per round instead of a full id listing.
_SETTLED: dict[tuple[str, str, str], tuple[str, str | None]] = {}


# mesh_meta key holding the cutoff of the most recent retention purge (see
# purge_old_records in the hook). The user asked not to keep anything older, so
# anti-entropy must never pull events at/below it -- a peer still holding them
# would otherwise re-feed (and re-project) purged history on the next gossip
# round. compact_oplog() does not use it: compaction trims only the oplog, so
# old events this node has never seen must still be accepted.
COMPACTION_WATERMARK_KEY = common.PURGED_BEFORE_KEY


def compaction_watermark(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(
            "SELECT value FROM mesh_meta WHERE key = ?", (COMPACTION_WATERMARK_KEY,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row else None


def record_compaction_watermark(conn: sqlite3.Connection, cutoff: str) -> None:
    # Advance-only: loosening retention later must not move the watermark back
    # and re-open the door to already-purged events. ISO-8601 UTC strings
    # compare chronologically, so a string comparison is exact here.
    conn.execute(
        """INSERT INTO mesh_meta(key, value) VALUES (?, ?)
           ON CONFLICT(key) DO UPDATE SET value = excluded.value
           WHERE excluded.value > mesh_meta.value""",
        (COMPACTION_WATERMARK_KEY, cutoff),
    )


# --------------------------------------------------------------------------- #
# Backfill / import -- give pre-mesh history (or a foreign database) an oplog
# representation so it can replicate.
# --------------------------------------------------------------------------- #
def emit_turns(conn: sqlite3.Connection, turn_ids: list[int], late: bool = False) -> None:
    """Emit events for these ``turns`` rows. ``late`` keeps turns completed
    long after they ran out of the propagation times."""
    marks = ", ".join("?" * len(turn_ids))
    for row in _turn_rows(conn, f"WHERE t.id IN ({marks}) ORDER BY t.recorded_at, t.id",
                          tuple(turn_ids)):
        if is_synthetic_session(row["session_id"]):
            continue
        event_id = emit_event(conn, row["machine_id"], "turn", turn_payload(row))
        if late:
            with _RUNTIME_LOCK:
                _RUNTIME["prop_recorded"].add(event_id)


def backfill(conn: sqlite3.Connection, origin_node: str) -> int:
    """Synthesize an event for every turn in the database. Idempotent.

    Turns that do not say which machine they ran on are taken to be
    ``origin_node``'s; all others keep their own machine as the origin.
    """
    ensure_schema(conn)
    common.assign_machine_ids(conn, origin_node)
    turns = [row for row in _turn_rows(conn) if not is_synthetic_session(row["session_id"])]
    for row in turns:
        emit_event(conn, row["machine_id"], "turn", turn_payload(row))
    conn.commit()
    return len(turns)


def upgrade_oplog(conn: sqlite3.Connection, node_id: str) -> int:
    """Replace events from releases up to 0.0.5, which did not say which
    machine a turn ran on and carried full tool inputs. Returns events emitted."""
    outdated = "entity <> 'turn' OR payload NOT LIKE '%\"machine_id\":%'"
    if not conn.execute(f"SELECT 1 FROM oplog WHERE {outdated} LIMIT 1").fetchone():
        return 0
    common.assign_machine_ids(conn, node_id)  # reads the old events, so before the delete
    conn.execute(f"DELETE FROM oplog WHERE {outdated}")
    conn.execute("DELETE FROM oplog_compacted")
    return backfill(conn, node_id)


def import_database(conn: sqlite3.Connection, other_db: Path, label: str | None) -> int:
    """Merge records from an independently-created database into this one.

    Works on an upgraded in-memory copy, so a database from any release will do
    and the file itself is never changed. Rows that do not say which machine
    they came from get ``label`` (or a stable id derived from the path), which
    keeps re-importing the same file idempotent. Returns the new turns.
    """
    ensure_schema(conn)
    fallback = label or f"import-{hashlib.sha256(str(other_db.resolve()).encode()).hexdigest()[:8]}"
    copy = sqlite3.connect(":memory:")
    src = sqlite3.connect(f"file:{other_db}?mode=ro", uri=True)
    try:
        src.backup(copy)
    finally:
        src.close()
    try:
        common.ensure_base_schema(copy)
        owner = common.get_meta(copy, common.LOCAL_MACHINE_KEY) or fallback
        common.assign_machine_ids(copy, owner)
        for machine_id, name, updated_at in copy.execute("SELECT * FROM machines").fetchall():
            common.record_machine_name(conn, machine_id, name, updated_at)
        applied = 0
        with _APPLY_LOCK:
            for row in _turn_rows(copy):
                if is_synthetic_session(row["session_id"]):
                    continue
                payload = turn_payload(row)
                before = conn.total_changes
                emit_event(conn, payload["machine_id"], "turn", payload)
                applied += conn.total_changes > before
                _project_turn(conn, payload)
            _import_tool_calls(conn, copy, owner)
            local = common.get_meta(conn, common.LOCAL_MACHINE_KEY)
            totals = copy.execute(
                f"SELECT {', '.join(common.TOTALS_COLUMNS)} FROM usage_hourly ORDER BY rev").fetchall()
            for machine_id in {row[0] for row in totals}:
                _store_totals(conn, machine_id, [r for r in totals if r[0] == machine_id], local,
                              from_peer=False)
            conn.commit()
        return applied
    finally:
        copy.close()


def _import_tool_calls(conn: sqlite3.Connection, copy: sqlite3.Connection, owner: str) -> None:
    """Copy tool-call detail from a database file the user chose to import."""
    for row_id, uid, session_id, turn_id, *detail, attached_to in copy.execute(
        """SELECT tc.id, tc.uid, tc.session_id, tc.turn_id, tc.recorded_at, tc.tool_name,
                  tc.tool_input, tc.exit_code, tc.error, t.turn_id
           FROM tool_calls tc LEFT JOIN turns t ON t.id = tc.turn_pk"""
    ).fetchall():
        uid = uid or hashlib.sha256(f"{owner}:{row_id}:{detail[0]}".encode()).hexdigest()[:32]
        turn = conn.execute("SELECT id FROM turns WHERE session_id = ? AND turn_id = ?",
                            (session_id, attached_to)).fetchone()
        conn.execute(
            """INSERT INTO tool_calls (uid, session_id, turn_id, recorded_at, tool_name,
                   tool_input, exit_code, error, turn_pk)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(uid) DO NOTHING""",
            (uid, session_id, turn_id, *detail, turn[0] if turn else None),
        )


# --------------------------------------------------------------------------- #
# Hourly totals and machine names
# --------------------------------------------------------------------------- #
def totals_revisions(conn: sqlite3.Connection) -> dict[str, int]:
    return dict(conn.execute("SELECT machine_id, MAX(rev) FROM usage_hourly GROUP BY machine_id"))


def _valid_totals_row(row: object, machine_id: str) -> tuple | None:
    """``row`` as a storable tuple, or None if a peer sent something malformed."""
    if not isinstance(row, (list, tuple)) or len(row) != len(common.TOTALS_COLUMNS):
        return None
    keys, numbers, tools, rev = row[:5], row[5:11], row[11], row[12]
    if not all(isinstance(v, str) for v in keys) or keys[0] != machine_id:
        return None
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d", keys[1]):
        return None
    if not all(_is_count(v) for v in (*numbers, rev)):
        return None
    return (*keys, *numbers, common.encode_tool_counts(common.decode_tool_counts(tools)), rev)


def _store_totals(conn: sqlite3.Connection, machine_id: str, rows: list,
                  local_machine: str | None, from_peer: bool = True) -> None:
    valid = [r for r in (_valid_totals_row(row, machine_id) for row in rows) if r]
    if len(valid) < len(rows):
        log("malformed hourly totals ignored", level="warning", event="totals_rejected",
            machine_id=machine_id, count=len(rows) - len(valid))
    if machine_id == local_machine:
        common.merge_own_totals(conn, machine_id, valid, from_peer)
    else:
        for row in valid:
            common.store_totals_row(conn, row)
    for model_key in {row[2] for row in valid if row[2]}:
        ensure_model_row(conn, model_key)  # so the dashboard can price it


def _pull_totals(cfg: dict, peer: str, remote_revisions: dict) -> None:
    """Fetch the hourly totals a peer holds that are newer than ours."""
    with _db() as conn:
        ours = totals_revisions(conn)
    for machine_id, newest in remote_revisions.items():
        held = ours.get(machine_id, -1)
        if type(newest) is not int or newest <= held:
            continue
        is_own = machine_id == cfg.get("node_id")
        after, own_rows = -1 if is_own else held, []
        while True:
            rows = _get_json(peer, _mesh_path(
                "/mesh/totals", cfg["mesh_id"], machine=machine_id, after=after)).get("rows") or []
            if is_own:
                own_rows += rows
            else:  # commit page by page: everything up to the last rev is then complete
                with _APPLY_LOCK, _db() as conn:
                    _store_totals(conn, machine_id, rows, None)
            if len(rows) < TOTALS_BATCH or type(rows[-1][-1]) is not int or rows[-1][-1] <= after:
                break
            after = rows[-1][-1]
        if own_rows:
            with _APPLY_LOCK, _db() as conn:
                _store_totals(conn, machine_id, own_rows, machine_id)


def _store_machine_names(cfg: dict, machines: object) -> None:
    with _APPLY_LOCK, _db() as conn:
        for entry in machines if isinstance(machines, list) else []:
            if isinstance(entry, list) and len(entry) == 3 and all(isinstance(v, str) for v in entry) \
                    and entry[0] != cfg.get("node_id"):
                common.record_machine_name(conn, *entry)


# --------------------------------------------------------------------------- #
# Version handshake
# --------------------------------------------------------------------------- #
def _current_app_version() -> str:
    with _RUNTIME_LOCK:
        return _RUNTIME.get("app_version") or common.APP_VERSION


def _same_version(hello: dict) -> bool:
    ours = _current_app_version()
    return bool(ours) and hello.get("app_version") == ours \
        and hello.get("schema_version") == SCHEMA_VERSION


def _host_key() -> str:
    """Tells two computers apart even if one is a clone of the other."""
    return hashlib.sha256(f"{socket.gethostname()}:{uuid.getnode()}".encode()).hexdigest()[:16]


def _refuse_peer(reason: str, address: str | None, hello: dict) -> None:
    """Remember a peer we will not sync with, for the dashboard's warning."""
    entry = {
        "reason": reason,  # "version" or "same_machine_id"
        "address": address,
        "node_id": hello.get("node_id"),
        "name": hello.get("name"),
        "version": hello.get("app_version") or None,
        "schema_version": hello.get("schema_version"),
        "last_seen": time.time(),
    }
    with _RUNTIME_LOCK:
        known = _accept_peer(address, entry["node_id"])  # replace what we knew about it
        for field in ("address", "node_id", "name", "version", "schema_version"):
            # Heartbeats from 0.0.5 omit what the same node says when asked.
            entry[field] = entry[field] or known.get(field)
        _RUNTIME["refused_peers"][entry["node_id"] or address] = entry
    log(
        "refused to sync with peer",
        level="warning",
        event="peer_refused",
        reason=reason,
        peer=address,
        remote_version=entry["version"],
        local_version=_current_app_version(),
    )


def _accept_peer(address: str | None, node_id: str | None) -> dict:
    """Drop a peer from the refused list; returns its last entry, if any."""
    known: dict = {}
    with _RUNTIME_LOCK:
        refused = _RUNTIME["refused_peers"]
        for key, entry in list(refused.items()):
            if (address and entry["address"] == address) or (node_id and entry["node_id"] == node_id):
                known = refused.pop(key)
    return known


def _version_rank(version: object, schema_version: object) -> tuple:
    numbers = tuple(int(n) for n in re.findall(r"\d+", str(version or "")))
    return (bool(version), numbers, schema_version if type(schema_version) is int else 0)


def version_warning() -> dict | None:
    """Which machines keep the mesh from syncing, and which of them (possibly
    this one) have to be updated. None while everything is compatible."""
    now = time.time()
    with _RUNTIME_LOCK:
        refused = [dict(e) for e in _RUNTIME["refused_peers"].values()
                   if now - e["last_seen"] <= REFUSED_PEER_TTL]
    if not refused:
        return None
    ours = _current_app_version()
    outdated = [e for e in refused if e["reason"] == "version"]
    ranks = [_version_rank(e["version"], e["schema_version"]) for e in outdated]
    our_rank = _version_rank(ours, SCHEMA_VERSION)
    newest = max([our_rank, *ranks])
    for entry, rank in zip(outdated, ranks):
        entry["needs_update"] = rank < newest
    refused.sort(key=lambda e: (e["name"] or "", e["address"] or ""))
    return {
        "this_machine": {
            "name": common.machine_identity().get("name"),
            "version": ours,
            "needs_update": our_rank < newest,
        },
        "newest_version": next(
            (e["version"] for e, r in zip(outdated, ranks) if r == newest and r > our_rank), ours),
        "peers": [{k: e.get(k) for k in ("reason", "address", "node_id", "name", "version",
                                         "needs_update")} for e in refused],
    }


def _handshake_ok(cfg: dict, peer: str, hello: dict) -> bool:
    """Decide from a peer's hello whether to sync with it."""
    if not hello.get("ok") and hello.get("mesh_id") != cfg["mesh_id"]:
        log(
            "skip peer due to mesh id mismatch",
            level="warning",
            event="mesh_mismatch",
            peer=peer,
            local_mesh_id=cfg.get("mesh_id"),
        )
        return False
    # v0.0.1 answered without "ok" but did name its mesh, so it gets this far.
    if hello.get("node_id") == cfg.get("node_id") and hello.get("host"):
        if hello["host"] == _host_key():
            return False  # our own address is in the peer list
        _refuse_peer("same_machine_id", peer, hello)
        return False
    if not _same_version(hello):
        _refuse_peer("version", peer, hello)
        return False
    _accept_peer(peer, hello.get("node_id"))
    return True


# --------------------------------------------------------------------------- #
# HTTP transport -- mesh endpoints (separate from the loopback dashboard server).
# --------------------------------------------------------------------------- #
def _valid_advertise(peer: object) -> bool:
    """True for a plausible ``host:port`` peer address.

    The /mesh/announce heartbeat is network-driven input, so anything that
    looks nothing like an address (or has a bogus port) must never reach the
    persisted config, let alone be dialed later by the gossip loop.
    """
    if not isinstance(peer, str):
        return False
    host, sep, port = peer.rpartition(":")
    if not sep or not host or not port.isdigit() or not (0 < int(port) <= 65535):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    return re.fullmatch(r"[A-Za-z0-9._-]+", host) is not None


class _PeerRegistry:
    """Configured seeds plus peers learned via startup registration."""

    def __init__(self, cfg: dict):
        self._mesh_id = cfg.get("mesh_id")
        self._peers = set(cfg.get("peers") or [])
        nodes = cfg.get("peer_nodes")
        self._nodes = dict(nodes) if isinstance(nodes, dict) else {}  # address -> machine id
        self._lock = threading.Lock()

    def all(self) -> list[str]:
        with self._lock:
            return sorted(self._peers)

    def add(self, peer: str) -> None:
        if not _valid_advertise(peer):
            if peer:
                log(f"ignored invalid peer address {peer!r}", level="warning")
            return
        with self._lock:
            if peer in self._peers:
                return
            self._peers.add(peer)
        self._save()

    def note_active(self, active: dict[str, str]) -> None:
        """Remember which machine answers at which address, and drop the old
        address of one that has moved. Host names stay: someone chose them."""
        with self._lock:
            before = (set(self._peers), dict(self._nodes))
            self._nodes.update({a: n for a, n in active.items() if a in self._peers and n})
            here = set(active.values())
            moved = {a for a in self._peers
                     if a not in active and self._nodes.get(a) in here
                     and _is_ipv4(a.rpartition(":")[0])}
            self._peers -= moved
            self._nodes = {a: n for a, n in self._nodes.items() if a in self._peers}
            if before == (self._peers, self._nodes):
                return
        for address in sorted(moved):
            log(f"forgot {address}: that machine now answers at another address")
        self._save()

    def _save(self) -> None:
        """Update only the peers in the config file, and only while it is still
        about this mesh: a sync that ends late must not undo leaving it."""
        with self._lock:
            peers, nodes = sorted(self._peers), dict(self._nodes)
        with _CONFIG_LOCK:
            stored = load_config()
            if not stored or stored.get("mesh_id") != self._mesh_id:
                return
            stored.update(peers=peers, peer_nodes=nodes)
            try:
                save_config(stored)
            except OSError:
                pass


def _make_mesh_handler(cfg: dict, registry: _PeerRegistry, app_version: str,
                       db_path: Path | None = None):
    db_path = db_path or DB_PATH
    class MeshHandler(BaseHTTPRequestHandler):
        def _send_json(self, obj, status=200, compress=None):
            raw_body = json.dumps(obj).encode("utf-8")
            accepts_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
            use_gzip = bool(compress if compress is not None else (accepts_gzip and cfg.get("compress_payloads", DEFAULT_COMPRESS_PAYLOADS)))
            body = gzip.compress(raw_body) if use_gzip and accepts_gzip else raw_body
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header(VERSION_HEADER, app_version)
            if use_gzip and accepts_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _mesh_authorized(self, presented_mesh_id: str | None) -> bool:
            return bool(presented_mesh_id) and presented_mesh_id == cfg.get("mesh_id")

        def _require_mesh_id(self, presented_mesh_id: str | None) -> bool:
            # Keeps separate meshes apart; this is not access control.
            if self._mesh_authorized(presented_mesh_id):
                return True
            self._send_json({"error": "mesh mismatch"}, status=403)
            return False

        def _require_peer(self, presented_mesh_id: str | None) -> bool:
            """Same mesh and same release, or the request is refused."""
            if not self._require_mesh_id(presented_mesh_id):
                return False
            if app_version and self.headers.get(VERSION_HEADER) == app_version:
                return True
            self._send_json({"error": "version mismatch", "app_version": app_version,
                             "schema_version": SCHEMA_VERSION}, status=426)
            return False

        def do_GET(self):  # noqa: N802
            path, _, query = self.path.partition("?")
            params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
            if path == "/mesh/discover":
                # Discovery probe: answers whether this node belongs to the
                # mesh id the caller presents, which is all that subnet
                # rediscovery and verifying a peer before joining need.
                presented = params.get("mesh_id")
                self._send_json({
                    "ok": bool(cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id")),
                    "mesh_id_match": bool(
                        presented and presented == cfg.get("mesh_id")
                    ),
                    "schema_version": SCHEMA_VERSION,
                })
            elif path == "/mesh/hello":
                # Always answered, whatever the caller runs: this is how two
                # nodes find out that their versions differ.
                if not self._mesh_authorized(params.get("mesh_id")):
                    self._send_json({"ok": False, "mesh_id_match": False})
                    return
                self._send_json({
                    "ok": True,
                    "mesh_id_match": True,
                    "node_id": cfg["node_id"],
                    "name": common.machine_identity().get("name"),
                    "host": _host_key(),
                    "schema_version": SCHEMA_VERSION,
                    "app_version": app_version,
                })
            elif path == "/mesh/digest":
                if not self._require_peer(params.get("mesh_id")):
                    return
                with _db(db_path) as conn:
                    origins = local_origin_counts(conn)
                    fingerprints = origin_fingerprints(conn)
                    totals = totals_revisions(conn)
                    machines = conn.execute(
                        "SELECT machine_id, name, updated_at FROM machines").fetchall()
                self._send_json({
                    "schema_version": SCHEMA_VERSION,
                    "origins": origins,
                    "fingerprints": fingerprints,
                    "totals": totals,
                    "machines": machines,
                })
            elif path == "/mesh/totals":
                if not self._require_peer(params.get("mesh_id")):
                    return
                try:
                    after = int(params.get("after", -1))
                except ValueError:
                    self._send_json({"error": "bad after"}, status=400)
                    return
                with _db(db_path) as conn:
                    rows = conn.execute(
                        f"SELECT {', '.join(common.TOTALS_COLUMNS)} FROM usage_hourly "
                        "WHERE machine_id = ? AND rev > ? ORDER BY rev LIMIT ?",
                        (params.get("machine", ""), after, TOTALS_BATCH)).fetchall()
                self._send_json({"rows": rows})
            elif path == "/mesh/event-ids":
                if not self._require_peer(params.get("mesh_id")):
                    return
                origin = params.get("origin", "")
                # `since` (compaction watermark) lets the requester skip event
                # ids it has already purged by retention, so a peer holding
                # them cannot resurrect deleted history.
                since = params.get("since")
                sql = "SELECT event_id FROM oplog WHERE origin_node = ?"
                bind = [origin]
                if since:
                    sql += " AND created_at > ?"
                    bind.append(since)
                sql += " ORDER BY lamport"
                with _db(db_path) as conn:
                    ids = [r[0] for r in conn.execute(sql, bind)]
                self._send_json({"origin": origin, "ids": ids})
            else:
                self._send_json({"error": "not found"}, status=404)

        def do_POST(self):  # noqa: N802
            path = self.path.partition("?")[0]
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            except (json.JSONDecodeError, ValueError):
                self._send_json({"error": "bad json"}, status=400)
                return
            if path == "/mesh/events":
                if not self._require_peer(body.get("mesh_id")):
                    return
                ids = body.get("ids") or []
                qmarks = ",".join("?" * len(ids))
                events = []
                if ids:
                    with _db(db_path) as conn:
                        for row in conn.execute(
                            f"""SELECT event_id, origin_node, lamport, created_at,
                                       entity, op, payload
                                FROM oplog WHERE event_id IN ({qmarks})
                                ORDER BY lamport""",
                            ids,
                        ):
                            events.append({
                                "event_id": row[0], "origin_node": row[1],
                                "lamport": row[2], "created_at": row[3],
                                "entity": row[4], "op": row[5], "payload": row[6],
                            })
                self._send_json({"events": events})
            elif path == "/mesh/announce":
                # Receiving end of the heartbeat in _announce().
                advertise = body.get("advertise")
                theirs = self.headers.get(VERSION_HEADER)
                if self._mesh_authorized(body.get("mesh_id")) and theirs != app_version:
                    # The other side may be unable to answer us, so its calls
                    # have to be enough to warn about it.
                    _refuse_peer("version", advertise if _valid_advertise(advertise) else None, {
                        "node_id": body.get("node_id"), "name": body.get("name"),
                        "app_version": theirs, "schema_version": body.get("schema_version"),
                    })
                if not self._require_peer(body.get("mesh_id")):
                    return
                if advertise:
                    registry.add(advertise)
                self._send_json({"ok": True})
            else:
                self._send_json({"error": "not found"}, status=404)

        def log_message(self, *args):  # silence default stderr logging
            pass

    return MeshHandler


class _ThreadingHTTPServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # On Windows this option would let two programs listen on the same port.
    allow_reuse_address = os.name != "nt"

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True, inherited_socket: int | None = None):
        self._inherited_socket = inherited_socket is not None
        if self._inherited_socket:
            super().__init__(server_address, RequestHandlerClass, bind_and_activate=False)
            self.socket = socket.socket(fileno=inherited_socket)
            self.server_address = self.socket.getsockname()
            return
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def server_activate(self) -> None:
        if self._inherited_socket:
            return
        super().server_activate()


# --------------------------------------------------------------------------- #
# HTTP client + gossip
# --------------------------------------------------------------------------- #
def _decode_response(resp) -> bytes:
    payload = resp.read()
    encoding = (resp.headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        return gzip.decompress(payload)
    return payload


def _get_json(peer: str, path: str, timeout: float = 5.0) -> dict:
    req = urllib.request.Request(
        f"http://{peer}{path}", method="GET",
        headers={"Accept-Encoding": "gzip", VERSION_HEADER: _current_app_version()},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(_decode_response(resp).decode("utf-8"))


def _post_json(peer: str, path: str, body: dict, timeout: float = 10.0) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://{peer}{path}", data=data,
        headers={"Content-Type": "application/json", "Accept-Encoding": "gzip",
                 VERSION_HEADER: _current_app_version()}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(_decode_response(resp).decode("utf-8"))


def _chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def _mesh_path(path: str, mesh_id: str, **params) -> str:
    query = {"mesh_id": mesh_id}
    query.update({key: value for key, value in params.items() if value is not None})
    return f"{path}?{urllib.parse.urlencode(query)}"


def sync_with_peer(cfg: dict, peer: str) -> int:
    """Pull everything this node is missing from one peer.

    Returns the number of events applied, 0 if the peer was refused. Raises the
    last network error once all retries are used up.
    """
    cfg = normalize_config(cfg) or {}
    attempts = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES)) + 1
    backoff = float(cfg.get("retry_backoff_seconds", DEFAULT_RETRY_BACKOFF_SECONDS))
    started = time.monotonic()
    for attempt in range(1, attempts + 1):
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", cfg["mesh_id"]))
            if not _handshake_ok(cfg, peer, hello):
                return 0

            remote = _get_json(peer, _mesh_path("/mesh/digest", cfg["mesh_id"]))
            with _db() as conn:
                local_fingerprints = origin_fingerprints(conn)
                watermark = compaction_watermark(conn)
            _store_machine_names(cfg, remote.get("machines"))
            applied = 0
            for origin, theirs in (remote.get("fingerprints") or {}).items():
                ours = local_fingerprints.get(origin)
                settled_key = (str(DB_PATH), peer, origin)
                if theirs == ours or _SETTLED.get(settled_key) == (theirs, ours):
                    continue
                applied_before, incomplete = applied, False
                remote_ids = _get_json(
                    peer,
                    _mesh_path("/mesh/event-ids", cfg["mesh_id"], origin=origin, since=watermark),
                ).get("ids", [])
                with _db() as conn:
                    have = {
                        r[0] for r in conn.execute(
                            "SELECT event_id FROM oplog WHERE origin_node = ? "
                            "UNION SELECT event_id FROM oplog_compacted WHERE origin_node = ?",
                            (origin, origin),
                        )
                    }
                missing = [i for i in remote_ids if i not in have]
                for batch in _chunks(missing, int(cfg.get("fetch_batch_size", FETCH_BATCH))):
                    events = _post_json(
                        peer, "/mesh/events", {"mesh_id": cfg["mesh_id"], "ids": batch}
                    ).get("events", [])
                    log(
                        "pulling sync batch",
                        level="debug",
                        event="sync_batch",
                        peer=peer,
                        origin=origin,
                        batch_size=len(batch),
                    )
                    with _APPLY_LOCK, _db() as conn:
                        # The hook may have purged since the ids were listed.
                        conn.execute("BEGIN IMMEDIATE")
                        purged_before = compaction_watermark(conn)
                        for ev in events:
                            try:
                                applied += apply_event(conn, ev, purged_before)
                            except Exception:  # logged there; the others still count
                                incomplete = True
                        conn.commit()
                if applied == applied_before and not incomplete:
                    _SETTLED[settled_key] = (theirs, ours)
            # After the turns: a total only ever replaces detail that is missing.
            _pull_totals(cfg, peer, remote.get("totals") or {})
            with _METRICS_LOCK:
                _METRICS["last_sync_at"] = datetime.now(timezone.utc).isoformat()
                _METRICS["last_sync_peer"] = peer
                _METRICS["last_sync_applied"] = applied
                _METRICS["last_sync_latency_ms"] = round((time.monotonic() - started) * 1000, 2)
            log(
                "sync completed",
                level="info",
                event="sync_complete",
                peer=peer,
                applied=applied,
                latency_ms=round((time.monotonic() - started) * 1000, 2),
            )
            return applied
        except Exception as exc:
            _record_metric("failed_sync_attempts")
            if attempt >= attempts:
                log(
                    "sync failed",
                    level="error",
                    event="sync_error",
                    peer=peer,
                    attempt=attempt,
                    error=str(exc),
                )
                raise
            log(
                "sync retrying",
                level="warning",
                event="sync_retry",
                peer=peer,
                attempt=attempt,
                backoff_seconds=round(backoff * attempt, 2),
                error=str(exc),
            )
            time.sleep(backoff * attempt)
    return 0


def sync_round(cfg: dict, registry: _PeerRegistry) -> int:
    total = 0
    with _RUNTIME_LOCK:
        _RUNTIME["syncing"] = True
    ok = True
    try:
        for peer in registry.all():
            try:
                total += sync_with_peer(cfg, peer)
                with _RUNTIME_LOCK:
                    _RUNTIME["peer_fail_counts"][peer] = 0
            except Exception as exc:  # network/peer errors are expected and non-fatal
                ok = False
                log(f"sync error {peer}: {exc}")
                _note_peer_failure(cfg, registry, peer)
        try:
            _update_liveness_and_propagation(cfg, registry)
        except Exception as exc:  # liveness probing is best-effort
            log(f"liveness error: {exc}", level="warning")
    finally:
        with _RUNTIME_LOCK:
            _RUNTIME["syncing"] = False
            _RUNTIME["last_sync_ok"] = ok
            _RUNTIME["last_sync_at"] = datetime.now(timezone.utc).isoformat()
    return total


def _note_peer_failure(cfg: dict, registry: _PeerRegistry, peer: str) -> None:
    """Tracks consecutive sync failures for ``peer``; once it's been dark for
    PEER_FAIL_THRESHOLD rounds, rescans the /24 it used to live on and adopts
    anything answering for our mesh_id. Recovers from the peer's remembered
    address going stale (e.g. a Hyper-V NAT switch regenerating its subnet)
    without waiting on the peer to reach us first. REDISCOVERY_COOLDOWN_SECONDS
    keeps a long-dead peer from being rescanned every round.
    """
    now = time.time()
    with _RUNTIME_LOCK:
        count = _RUNTIME["peer_fail_counts"].get(peer, 0) + 1
        _RUNTIME["peer_fail_counts"][peer] = count
        last_attempt = _RUNTIME["peer_last_rediscovery"].get(peer, 0)
        due = count >= PEER_FAIL_THRESHOLD and (now - last_attempt) >= REDISCOVERY_COOLDOWN_SECONDS
        if due:
            _RUNTIME["peer_last_rediscovery"][peer] = now
    if due:
        _rediscover_peer(cfg, registry, peer)


def _rediscover_peer(cfg: dict, registry: _PeerRegistry, peer: str) -> None:
    """Rescans the /24 subnet a dark peer used to live on and adopts anything
    that answers for our mesh_id, in case its address changed under it."""
    host, _, port_str = peer.rpartition(":")
    try:
        subnet = str(ipaddress.ip_network(f"{host}/24", strict=False))
        port = int(port_str)
    except ValueError:
        return
    _adopt_peers(cfg, registry, port, [subnet])


def _adopt_peers(cfg: dict, registry: _PeerRegistry, port: int,
                 subnets: list[str] | None = None) -> None:
    """Scan for machines of our mesh (all local subnets by default) and add them."""
    try:
        found = discover_meshes(port=port, subnets=subnets)
    except Exception as exc:
        log(f"peer scan error: {exc}", level="warning")
        return
    known = set(registry.all())
    if port == int(cfg.get("listen_port", DEFAULT_PORT)):
        known |= {f"{ip}:{port}" for ip in _own_ips()}  # the scan also finds this machine
    for entry in found.get("meshes", []):
        if entry.get("mesh_id") != cfg.get("mesh_id"):
            continue
        for node in entry.get("nodes", []):
            advertise = node.get("advertise")
            if advertise and advertise not in known:
                registry.add(advertise)
                log(f"found peer {advertise} on {', '.join(found.get('subnets') or [])}")


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _is_local_address(ip: str) -> bool:
    """True while one of this machine's network interfaces has ``ip``."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.bind((ip, 0))
            return True
        except OSError:
            return False


def _own_address(cfg: dict, peer: str | None = None) -> str | None:
    """The ``host:port`` at which ``peer`` can reach this machine, or None if
    it cannot. Worked out anew each time: a laptop's address changes, and a
    machine on several networks has one on each.
    """
    peer_host = peer.rpartition(":")[0] if peer else ""
    listen = cfg.get("listen_host") or "0.0.0.0"
    chosen = str(cfg.get("advertise_host") or "")
    if listen == "127.0.0.1":
        host = listen
    elif chosen and (cfg.get("advertise_fixed") or not _is_ipv4(chosen)):
        host = chosen
    elif listen != "0.0.0.0":
        if not _is_local_address(listen):
            return None  # the network it belonged to is gone
        host = listen
    else:
        host = detect_lan_ip(peer_host) if peer_host else detect_lan_ip()
    if _is_loopback(host) and not _is_loopback(peer_host):
        return None
    return f"{host}:{cfg.get('advertise_port', DEFAULT_PORT)}"


def _announce(cfg: dict, registry: _PeerRegistry) -> None:
    """Heartbeat: called every gossip round to push our current address to every
    peer we already know. We are the one initiating the connection, so this
    recovers a peer that can no longer reach us (e.g. our address changed)
    even though that peer's own outbound attempts to us keep failing --
    its inability to reach us is irrelevant, since we're the one reaching it."""
    for peer in registry.all():
        try:
            _post_json(peer, "/mesh/announce",
                       {"mesh_id": cfg["mesh_id"], "node_id": cfg["node_id"],
                        "name": common.machine_identity().get("name"),
                        "schema_version": SCHEMA_VERSION,
                        "advertise": _own_address(cfg, peer)}, timeout=5.0)
        except Exception as exc:
            log(f"announce error {peer}: {exc}")


def start_mesh(app_version: str = "", db_path: Path | None = None, inherited_socket: int | None = None) -> bool:
    """Start the mesh HTTP server and gossip daemon if mesh is enabled.

    Returns True if the server accepts connections. If its address or port is
    not available, the daemon still syncs from peers, tries again every round,
    and ``runtime_status`` says what is wrong. Safe to call from the dashboard server; all
    work happens on daemon threads. Any previously-running mesh (started in this
    process) is stopped first so create/join/leave can reconfigure at runtime.
    """
    cfg = load_config()
    if not (cfg and cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id")):
        return False

    stop_mesh()  # tear down any prior in-process mesh before rebinding

    app_version = app_version or common.APP_VERSION
    with _db(db_path) as conn:
        machine_id = common.prepare_database(conn)["machine_id"]
        if cfg["node_id"] != machine_id:
            # ~/.claude was copied from another machine, which keeps the old id.
            cfg["node_id"] = machine_id
            save_config(cfg)
        ensure_schema(conn)
        upgrade_oplog(conn, machine_id)
        seed_prop_ids = _existing_propagation_ids(conn, cfg["node_id"])

    registry = _PeerRegistry(cfg)
    host = cfg.get("listen_host", "0.0.0.0")
    port = int(cfg.get("listen_port", DEFAULT_PORT))
    handler = _make_mesh_handler(cfg, registry, app_version, db_path)
    stop_event = threading.Event()

    def _listen(inherited: int | None = None) -> bool:
        try:
            server = _ThreadingHTTPServer((host, port), handler, inherited_socket=inherited)
        except OSError as exc:
            problem = {"reason": "port_in_use" if _is_local_address(host) else "address_gone",
                       "host": host, "port": port}
            with _RUNTIME_LOCK:
                is_news = _RUNTIME["listen_problem"] != problem
                if not stop_event.is_set():
                    _RUNTIME["listen_problem"] = problem
            if is_news:
                log(f"mesh server cannot listen on {host}:{port}, will keep trying: {exc}",
                    level="warning")
            return False
        with _RUNTIME_LOCK:
            stopped = stop_event.is_set()
            if not stopped:
                _RUNTIME.update(server=server, listen_problem=None)
        if stopped:
            server.server_close()
            return False
        threading.Thread(target=server.serve_forever, daemon=True).start()
        log(f"mesh server listening on {host}:{port} (mesh_id={cfg['mesh_id']})")
        return True

    with _RUNTIME_LOCK:
        _RUNTIME["listen_problem"] = None
        _RUNTIME["stop_event"] = stop_event
        _RUNTIME["app_version"] = app_version
        _RUNTIME["refused_peers"] = {}
        _RUNTIME["started_at"] = time.time()
        _RUNTIME["active_peers"] = {}
        _RUNTIME["prop_seconds"] = deque(maxlen=PROPAGATION_WINDOW)
        _RUNTIME["prop_recorded"] = seed_prop_ids
        _RUNTIME["peer_fail_counts"] = {}
        _RUNTIME["peer_last_rediscovery"] = {}
    listening = _listen(inherited_socket)

    def _daemon():
        interval = int(cfg.get("sync_interval_seconds", DEFAULT_SYNC_INTERVAL))
        search_at, search_gap = 0.0, PEER_SEARCH_SECONDS
        while not stop_event.is_set():
            with _RUNTIME_LOCK:
                has_server = _RUNTIME.get("server") is not None
            if not has_server:
                _listen()
            if cfg.get("find_peers") and not registry.all() and time.monotonic() >= search_at:
                _adopt_peers(cfg, registry, port)
                search_at = time.monotonic() + search_gap
                search_gap = min(search_gap * 2, PEER_SEARCH_MAX_SECONDS)
            _announce(cfg, registry)  # heartbeat: re-registers us with every known peer
            sync_round(cfg, registry)
            stop_event.wait(interval)

    threading.Thread(target=_daemon, daemon=True).start()
    return listening


def stop_mesh() -> bool:
    """Stop the in-process mesh server and gossip daemon, if running.

    Returns True if something was stopped. Replication history is untouched.
    """
    with _RUNTIME_LOCK:
        server = _RUNTIME.get("server")
        stop_event = _RUNTIME.get("stop_event")
        _RUNTIME["server"] = None
        _RUNTIME["stop_event"] = None
        _RUNTIME["listen_problem"] = None
        _RUNTIME["started_at"] = None
        _RUNTIME["refused_peers"] = {}
        _RUNTIME["syncing"] = False
        _RUNTIME["active_peers"] = {}
    if stop_event is not None:
        stop_event.set()
    if server is not None:
        try:
            server.shutdown()
        except Exception:
            pass
        try:
            server.server_close()
        except Exception:
            pass
        log("mesh server stopped")
    return server is not None or stop_event is not None


# --------------------------------------------------------------------------- #
# Local subnet discovery + live status (dashboard-driven configuration)
# --------------------------------------------------------------------------- #
def list_local_ipv4s() -> list[str]:
    """Best-effort set of this host's non-loopback IPv4 addresses across NICs.

    Used only as a fallback when the OS network tools cannot be queried for the
    real per-interface netmask (see :func:`list_local_interfaces`).
    """
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if isinstance(addr, str) and addr:
                ips.add(addr)
    except OSError:
        pass
    primary = detect_lan_ip()
    if primary:
        ips.add(primary)
    return sorted(ip for ip in ips if not ipaddress.ip_address(ip).is_loopback)


def _netmask_to_prefix(mask: str) -> int | None:
    """Convert a netmask to a prefix length.

    Accepts a dotted-quad (``255.255.255.0``), a hex mask (``0xffffff00``) as
    printed by BSD/macOS ``ifconfig``, or a bare prefix (``24``).
    """
    mask = (mask or "").strip()
    if not mask:
        return None
    try:
        if mask.lower().startswith("0x"):
            dotted = str(ipaddress.IPv4Address(int(mask, 16)))
        elif "." in mask:
            dotted = mask
        else:
            prefix = int(mask)
            return prefix if 0 <= prefix <= 32 else None
        return ipaddress.IPv4Network(f"0.0.0.0/{dotted}").prefixlen
    except (ValueError, ipaddress.AddressValueError, ipaddress.NetmaskValueError):
        return None


def _parse_ip_addr_output(text: str) -> list[tuple[str, int]]:
    """Parse ``ip -o -f inet addr show`` (Linux iproute2) output.

    Each address already carries its prefix, e.g. ``inet 192.168.1.50/24``.
    """
    out: list[tuple[str, int]] = []
    for match in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", text):
        out.append((match.group(1), int(match.group(2))))
    return out


def _parse_ifconfig_output(text: str) -> list[tuple[str, int]]:
    """Parse ``ifconfig`` output (BSD/macOS hex masks or Linux dotted masks)."""
    out: list[tuple[str, int]] = []
    pattern = re.compile(
        r"inet (?:addr:)?(\d+\.\d+\.\d+\.\d+).*?"
        r"(?:netmask|Mask:?)\s*(0x[0-9a-fA-F]+|\d+\.\d+\.\d+\.\d+)",
        re.IGNORECASE,
    )
    for match in pattern.finditer(text):
        prefix = _netmask_to_prefix(match.group(2))
        if prefix is not None:
            out.append((match.group(1), prefix))
    return out


def _parse_windows_ipconfig_output(text: str) -> list[tuple[str, int]]:
    """Parse Windows ``ipconfig`` output, pairing each IPv4 with its subnet mask."""
    out: list[tuple[str, int]] = []
    pending_ip: str | None = None
    for line in text.splitlines():
        ipv4 = re.search(r"IPv4 Address.*?:\s*([\d.]+)", line)
        if ipv4:
            pending_ip = ipv4.group(1).strip()
            continue
        mask = re.search(r"Subnet Mask.*?:\s*([\d.]+)", line)
        if mask and pending_ip:
            prefix = _netmask_to_prefix(mask.group(1).strip())
            if prefix is not None:
                out.append((pending_ip, prefix))
            pending_ip = None
    return out


def list_local_interfaces() -> list[tuple[str, int]]:
    """Enumerate active NICs as ``(ipv4, prefix_length)`` from the OS.

    Subnets are read from the machine's real interface configuration rather than
    assumed, so discovery scans exactly the networks this host is attached to.
    Loopback, link-local and unspecified addresses are skipped. Returns an empty
    list if no network tool could be queried (callers then fall back).
    """
    if platform.system() == "Windows":
        commands: list[tuple[list[str], object]] = [
            (["ipconfig"], _parse_windows_ipconfig_output),
        ]
    else:
        commands = [
            (["ip", "-o", "-f", "inet", "addr", "show"], _parse_ip_addr_output),
            (["ifconfig", "-a"], _parse_ifconfig_output),
            (["ifconfig"], _parse_ifconfig_output),
        ]
    for argv, parser in commands:
        try:
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if not proc.stdout:
            continue
        result: list[tuple[str, int]] = []
        for ip, prefix in parser(proc.stdout):  # type: ignore[operator]
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
                continue
            if not (0 <= prefix <= 32):
                continue
            result.append((ip, prefix))
        if result:
            return result
    return []


def subnets_from_ips(ips: list[str], prefix: int = 24) -> list[str]:
    """Derive unique CIDR subnets (default /24) covering the given IPv4 addresses.

    Fallback only, used when real NIC netmasks cannot be read from the OS.
    """
    nets: list[str] = []
    seen: set[str] = set()
    for ip in ips:
        try:
            net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
        except ValueError:
            continue
        key = str(net)
        if key not in seen:
            seen.add(key)
            nets.append(key)
    return nets


def list_local_subnets(fallback_prefix: int = 24) -> list[str]:
    """All local IPv4 subnets, taken from the active NIC(s) real netmasks.

    Falls back to approximating each detected address as a /``fallback_prefix``
    network only when the OS interface list cannot be obtained.
    """
    subnets: list[str] = []
    seen: set[str] = set()
    for ip, prefix in list_local_interfaces():
        try:
            net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
        except ValueError:
            continue
        key = str(net)
        if key not in seen:
            seen.add(key)
            subnets.append(key)
    if subnets:
        return subnets
    return subnets_from_ips(list_local_ipv4s(), fallback_prefix)


def _hosts_for_subnets(subnets: list[str], cap: int = DISCOVERY_MAX_HOSTS) -> list[str]:
    """Addresses to scan, at most ``cap``. The network with the default route
    comes first and then the smaller ones, so that a large virtual network
    (WSL, Hyper-V) cannot use up the cap before the real one is reached."""
    own = ipaddress.ip_address(detect_lan_ip())
    networks = []
    for cidr in subnets:
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    networks.sort(key=lambda net: (own not in net, net.num_addresses))
    hosts: list[str] = []
    for net in networks:
        candidates = net.hosts()
        if own in net and net.num_addresses > cap:  # too large: the part around us
            start = max(int(net.network_address) + 1, int(own) - cap // 2)
            candidates = (net.network_address + i
                          for i in range(start - int(net.network_address), net.num_addresses - 1))
        hosts += [str(host) for host in itertools.islice(candidates, cap - len(hosts))]
    return hosts


def _own_ips() -> set[str]:
    return {"127.0.0.1", *list_local_ipv4s(), *(ip for ip, _ in list_local_interfaces())}


def probe_discovery(host: str, port: int = DEFAULT_PORT,
                    timeout: float = DISCOVERY_TIMEOUT,
                    mesh_id: str | None = None) -> dict | None:
    """Probe a host with the discovery endpoint.

    When ``mesh_id`` is supplied, ``mesh_id_match`` says whether the host
    belongs to that mesh. Returns None for unreachable hosts or
    non-drachometer services.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) != 0:
                return None
        except OSError:
            return None
    try:
        answer = _get_json(
            f"{host}:{port}",
            _mesh_path("/mesh/discover", mesh_id) if mesh_id else "/mesh/discover",
            timeout=timeout,
        )
    except Exception:
        return None
    if not isinstance(answer, dict) or not answer.get("ok"):
        return None
    # Early releases named their mesh instead of saying whether it matches.
    matches = answer.get("mesh_id_match", bool(mesh_id) and answer.get("mesh_id") == mesh_id)
    result = {
        "advertise": f"{host}:{port}",
        "mesh_id_match": bool(matches),
        "schema_version": answer.get("schema_version"),
    }
    if mesh_id and result["mesh_id_match"]:
        result["mesh_id"] = mesh_id
        result["node_id"] = None
    return result


def probe_node(host: str, port: int = DEFAULT_PORT, timeout: float = DISCOVERY_TIMEOUT,
               mesh_id: str | None = None) -> dict | None:
    """Return a peer's hello payload only when it proves membership in ``mesh_id``."""
    if not mesh_id:
        return None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        try:
            if sock.connect_ex((host, port)) != 0:
                return None
        except OSError:
            return None
    try:
        hello = _get_json(f"{host}:{port}", _mesh_path("/mesh/hello", mesh_id), timeout=timeout)
    except Exception:
        return None
    if not isinstance(hello, dict) or not hello.get("ok"):
        return None
    hello["mesh_id"] = mesh_id
    hello["advertise"] = f"{host}:{port}"
    return hello


def _group_meshes(hellos: list[dict], current_mesh_id: str | None) -> list[dict]:
    """Group ``/mesh/hello`` responses into per-mesh summaries."""
    grouped: dict[str, dict] = {}
    for hello in hellos:
        mesh_id = hello.get("mesh_id")
        if not mesh_id:
            continue
        name, _, suffix = str(mesh_id).rpartition("-")
        if not name:  # no dash -> treat whole id as the name
            name, suffix = str(mesh_id), ""
        entry = grouped.setdefault(mesh_id, {
            "mesh_id": mesh_id,
            "name": name,
            "suffix": suffix,
            "nodes": [],
            "is_current": bool(current_mesh_id) and mesh_id == current_mesh_id,
        })
        node = {"advertise": hello.get("advertise"), "node_id": hello.get("node_id")}
        if node not in entry["nodes"]:
            entry["nodes"].append(node)
    result = []
    for entry in grouped.values():
        entry["node_count"] = len(entry["nodes"])
        result.append(entry)
    result.sort(key=lambda e: (not e["is_current"], e["name"], e["suffix"]))
    return result


def discover_meshes(port: int = DEFAULT_PORT, timeout: float = DISCOVERY_TIMEOUT,
                    subnets: list[str] | None = None,
                    max_workers: int = DISCOVERY_MAX_WORKERS) -> dict:
    """Scan local subnets on all enabled NICs for reachable drachometer nodes.

    Nodes answering for the mesh this node currently belongs to are grouped
    under it (this is what lets a dark peer be rediscovered after its address
    changed). Every other reachable drachometer node is reported in
    ``unmatched_nodes`` by address only. The result is cached for the
    live-status endpoint so the header indicator can list nearby nodes without
    re-scanning every poll.
    """
    cfg = load_config() or {}
    current = cfg.get("mesh_id") if cfg.get("enabled") else None
    subnets = subnets if subnets is not None else list_local_subnets()
    hosts = _hosts_for_subnets(subnets)
    probes: list[dict] = []
    if hosts:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(hosts))) as pool:
            for probe in pool.map(
                lambda h: probe_discovery(h, port, timeout, mesh_id=current), hosts
            ):
                if probe:
                    probes.append(probe)
    matched = [p for p in probes if p.get("mesh_id")]
    unmatched = [
        {"advertise": p["advertise"], "node_id": None}
        for p in probes
        if not p.get("mesh_id")
    ]
    meshes = _group_meshes(matched, current)
    result = {
        "subnets": subnets,
        "scanned_hosts": len(hosts),
        "meshes": meshes,
        "unmatched_nodes": unmatched,
        "current_mesh_id": current,
        "scanned_at": datetime.now(timezone.utc).isoformat(),
    }
    with _RUNTIME_LOCK:
        _RUNTIME["last_scan"] = result
    return result


def _update_liveness_and_propagation(cfg: dict, registry: _PeerRegistry) -> None:
    """Probe configured peers for liveness and update propagation timings.

    A peer counts as *active* when it responds to ``/mesh/hello`` with our mesh
    id. For every locally-originated event, the time until it is present on all
    active peers is recorded (rolling window) as the propagation latency.
    """
    node_id = cfg.get("node_id")
    mesh_id = cfg.get("mesh_id")
    if not isinstance(mesh_id, str) or not mesh_id:
        return
    now = time.time()
    active: dict[str, dict] = {}
    peer_has: dict[str, set[str]] = {}
    for peer in registry.all():
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", mesh_id), timeout=2.0)
        except Exception:
            continue
        if not hello.get("ok") or not _same_version(hello) or hello.get("node_id") == node_id:
            continue
        active[peer] = {"last_seen": now, "node_id": hello.get("node_id"),
                        "name": hello.get("name")}
        try:
            ids = _get_json(
                peer, _mesh_path("/mesh/event-ids", mesh_id, origin=node_id), timeout=3.0
            ).get("ids", [])
            peer_has[peer] = set(ids)
        except Exception:
            peer_has[peer] = set()
    with _RUNTIME_LOCK:
        _RUNTIME["active_peers"] = active
    registry.note_active({peer: info["node_id"] for peer, info in active.items()})
    if not active:
        return  # nothing to propagate to; propagation time is undefined
    try:
        with _db() as conn:
            rows = conn.execute(
                "SELECT event_id, created_at FROM oplog WHERE origin_node = ? "
                "ORDER BY lamport DESC LIMIT ?",
                (node_id, PROPAGATION_WINDOW * 4),
            ).fetchall()
    except sqlite3.Error:
        return
    _record_propagations(_newly_recorded(rows), peer_has, now)


def _newly_recorded(rows: list[tuple]) -> list[tuple]:
    """Drop events that complete an earlier turn: they carry that turn's time,
    which says nothing about how fast they spread. ``rows`` is newest first."""
    fresh, latest = [], ""
    for event_id, created_at in reversed(rows):
        if created_at > latest:
            fresh.append((event_id, created_at))
            latest = created_at
    return fresh


def _existing_propagation_ids(conn: sqlite3.Connection, node_id: str) -> set[str]:
    """Event ids already sitting in the oplog for ``node_id``.

    Seeded into ``prop_recorded`` on mesh (re)start so a restart doesn't treat
    already-propagated backlog as a fresh completion and time it from its true
    (possibly very old) ``created_at`` -- that's what previously inflated
    "Mean propagation" to reflect calendar age / peer downtime instead of
    actual replication latency.
    """
    return {
        row[0] for row in conn.execute(
            "SELECT event_id FROM oplog WHERE origin_node = ? "
            "ORDER BY lamport DESC LIMIT ?",
            (node_id, PROPAGATION_WINDOW * 4),
        )
    }


def _record_propagations(rows, peer_has: dict[str, set[str]], now: float) -> int:
    """Record propagation latency for events now present on every active peer.

    ``rows`` is an iterable of ``(event_id, created_at_iso)``. Returns the number
    of newly-recorded propagation samples. Pure enough to unit-test directly.
    """
    if not peer_has:
        return 0
    recorded = 0
    with _RUNTIME_LOCK:
        already = _RUNTIME["prop_recorded"]
        window = _RUNTIME["prop_seconds"]
        for event_id, created_at in rows:
            if event_id in already:
                continue
            if not all(event_id in have for have in peer_has.values()):
                continue
            try:
                created = datetime.fromisoformat(str(created_at))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            seconds = max(0.0, now - created.timestamp())
            window.append(seconds)
            already.add(event_id)
            recorded += 1
    return recorded


def mesh_uptime_seconds() -> float | None:
    with _RUNTIME_LOCK:
        started = _RUNTIME.get("started_at")
    if not started:
        return None
    return max(0.0, time.time() - started)


def active_peers() -> list[dict]:
    now = time.time()
    with _RUNTIME_LOCK:
        peers = dict(_RUNTIME.get("active_peers") or {})
    out = []
    for advertise, info in peers.items():
        if now - info.get("last_seen", 0) <= PEER_ACTIVE_TTL:
            out.append({"advertise": advertise, "node_id": info.get("node_id"),
                        "name": info.get("name")})
    out.sort(key=lambda p: p["advertise"] or "")
    return out


def mean_propagation_seconds() -> float | None:
    with _RUNTIME_LOCK:
        window = list(_RUNTIME.get("prop_seconds") or [])
    if not window:
        return None
    return round(sum(window) / len(window), 3)


def runtime_status() -> dict:
    """Aggregate live mesh status for the dashboard header/indicator and modal."""
    cfg = load_config() or {}
    enabled = bool(cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id"))
    peers = active_peers()
    with _RUNTIME_LOCK:
        syncing = bool(_RUNTIME.get("syncing"))
        last_sync_ok = _RUNTIME.get("last_sync_ok")
        last_sync_at = _RUNTIME.get("last_sync_at")
        running = _RUNTIME.get("server") is not None
        last_scan = _RUNTIME.get("last_scan")
        listen_problem = _RUNTIME.get("listen_problem")
    listen_host = cfg.get("listen_host") or "0.0.0.0"
    if running and not _is_local_address(listen_host):
        # The server is still there, but nothing can arrive at this address.
        listen_problem = {"reason": "address_gone", "host": listen_host,
                          "port": int(cfg.get("listen_port", DEFAULT_PORT))}
    unmatched = []
    if last_scan:
        unmatched = list(last_scan.get("unmatched_nodes") or [])
    return {
        "available": True,
        "enabled": enabled,
        "running": running,
        "mesh_id": cfg.get("mesh_id") if enabled else None,
        "node_id": cfg.get("node_id") if enabled else None,
        "app_version": _current_app_version(),
        "version_warning": version_warning() if enabled else None,
        "mesh_name": (cfg.get("mesh_id") or "").rpartition("-")[0] if enabled else None,
        "listen_problem": listen_problem if enabled else None,
        "searching_for_peers": enabled and bool(cfg.get("find_peers")) and not cfg.get("peers"),
        "connected": enabled and len(peers) >= 1,
        "peer_count": len(peers),
        "active_peers": peers,
        "syncing": syncing,
        "last_sync_ok": last_sync_ok,
        "last_sync_at": last_sync_at,
        "uptime_seconds": mesh_uptime_seconds() if enabled else None,
        "mean_propagation_seconds": mean_propagation_seconds() if enabled else None,
        "adjacent_meshes": [],
        "nearby_nodes": unmatched,
        "listen_host": listen_host,
        "listen_port": int(cfg.get("listen_port", DEFAULT_PORT)),
        # What other nodes should be told to reach us: the advertise address
        # pairs with the mesh id in the share string the dashboard copies.
        # None when no other machine can reach us.
        "lan_ip": detect_lan_ip(),
        "advertise": _own_address(cfg),
    }


def _is_ipv4(value: str) -> bool:
    try:
        ipaddress.IPv4Address(value)
        return True
    except ValueError:
        return False


def _advertise_for_listen(host: str, current: str | None) -> str:
    """Advertised address consistent with a listen (bind) address.

    set_listen_host must keep the pair coherent: binding to one interface
    makes any other advertised address unreachable, and even when binding to
    all interfaces an advertise IP that is no longer assigned to any
    interface is stale -- peers and the dashboard share string would keep
    pointing at nothing. Configured hostnames are kept wherever they can
    still make sense (they are a deliberate choice we cannot re-derive).
    """
    current = (current or "").strip()
    if host == "127.0.0.1":
        # Loopback-only listener: the loopback address is the only thing
        # that can reach us (useful for same-host testing).
        return "127.0.0.1"
    if host not in (None, "", "0.0.0.0"):
        # Bound to one specific interface: that address is exactly where
        # peers can reach us. Keep a configured hostname only while it
        # still resolves to this same interface.
        if current and not _is_ipv4(current):
            try:
                resolved = {
                    info[4][0]
                    for info in socket.getaddrinfo(current, None, socket.AF_INET)
                }
            except OSError:
                resolved = set()
            if host in resolved:
                return current
        return host
    # Listening on all interfaces: keep the current advertise address when
    # it is a hostname, or an IP still assigned to some interface; replace
    # a stale IP with the best current LAN address.
    if current and (
        not _is_ipv4(current) or current in {ip for ip, _ in list_local_interfaces()}
    ):
        return current
    return detect_lan_ip()


def set_listen_host(host: str | None) -> dict:
    """Persist the mesh listener bind address and restart the mesh server.

    Accepts only 0.0.0.0, the loopback address, or an IPv4 currently configured
    on one of this machine's interfaces -- the dashboard's listen-interface
    selector offers exactly those choices, and everything else is rejected
    rather than written into the config to fail at next bind.

    The advertised address is kept consistent with the new bind address: it
    is the address peers are told to reach us on (and half of the share
    string), so changing interfaces without updating it would advertise an
    address that may no longer accept mesh connections.
    """
    if not load_config():
        return {"ok": False, "error": "mesh is not configured"}
    if host not in {None, "", "0.0.0.0", "127.0.0.1"} and host not in {
        ip for ip, _ in list_local_interfaces()
    }:
        return {"ok": False, "error": f"not a local interface address: {host}"}
    with _CONFIG_LOCK:
        cfg = load_config() or {}
        cfg["listen_host"] = host or "0.0.0.0"
        previous_advertise = cfg.get("advertise_host")
        cfg["advertise_host"] = _advertise_for_listen(cfg["listen_host"], previous_advertise)
        if cfg["advertise_host"] != previous_advertise:
            cfg.pop("advertise_fixed", None)
        save_config(cfg)
    log(f"listen host set to {cfg['listen_host']}; advertise host {cfg['advertise_host']}")
    if cfg["advertise_host"] != previous_advertise:
        log(
            f"advertise host updated from {previous_advertise!r} to "
            f"{cfg['advertise_host']!r} to match the new listen interface"
        )
    started = False
    if cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id"):
        started = start_mesh(_current_app_version())
    return {
        "ok": True,
        "listen_host": cfg["listen_host"],
        "advertise_host": cfg["advertise_host"],
        "advertise_changed": cfg["advertise_host"] != previous_advertise,
        "started": started,
    }


# --------------------------------------------------------------------------- #
# Runtime create / join / leave (invoked from the dashboard control API)
# --------------------------------------------------------------------------- #
def _forget_peers(cfg: dict) -> None:
    cfg["peers"] = []
    cfg.pop("peer_nodes", None)
    cfg.pop("find_peers", None)


def leave_mesh() -> dict:
    """Leave the current mesh: stop replicating and clear the mesh identity.

    History (oplog + base tables) is preserved. The stable ``node_id`` is kept so
    re-joining later reuses the same identity. Only one mesh can be joined at a
    time, so leaving fully clears ``mesh_id`` and configured peers.
    """
    stop_mesh()
    with _CONFIG_LOCK:
        cfg = load_config() or {}
        left = cfg.get("mesh_id")
        cfg["enabled"] = False
        cfg["mesh_id"] = None
        _forget_peers(cfg)
        save_config(cfg)
    with _RUNTIME_LOCK:
        _RUNTIME["prop_seconds"] = deque(maxlen=PROPAGATION_WINDOW)
        _RUNTIME["prop_recorded"] = set()
        _RUNTIME["active_peers"] = {}
    log(f"left mesh {left}")
    return {"left": left}


def create_mesh_runtime(name: str | None = None, port: int = DEFAULT_PORT,
                        advertise: str | None = None,
                        peers: list[str] | None = None, restart: bool = True) -> dict:
    """Create a new mesh on this node and (optionally) bring it up immediately."""
    cfg, emitted = enable_new_mesh(name, port, advertise, peers or [])
    started = start_mesh(_current_app_version()) if restart else False
    return {"mesh_id": cfg["mesh_id"], "node_id": cfg["node_id"],
            "backfilled": emitted, "started": started}


def join_mesh_runtime(mesh_id: str, port: int = DEFAULT_PORT, advertise: str | None = None,
                      peers: list[str] | None = None, restart: bool = True) -> dict:
    """Join an existing mesh by id and (optionally) bring it up immediately.

    Leaving any current mesh first enforces the single-mesh invariant.
    """
    if load_config() and (load_config() or {}).get("mesh_id"):
        leave_mesh()
    cfg, emitted = join_mesh(mesh_id, port, advertise, peers or [])
    started = start_mesh(_current_app_version()) if restart else False
    return {"mesh_id": cfg["mesh_id"], "node_id": cfg["node_id"],
            "backfilled": emitted, "started": started}


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _new_node_config(mesh_id: str, port: int, advertise: str | None,
                     peers: list[str], existing: dict | None) -> dict:
    cfg = dict(existing or {})
    if cfg.get("mesh_id") not in (None, mesh_id):
        _forget_peers(cfg)  # they belong to the mesh this machine was in
    cfg["enabled"] = True
    cfg["node_id"] = common.machine_identity()["machine_id"]  # stable across re-runs
    cfg["mesh_id"] = mesh_id
    cfg["schema_version"] = SCHEMA_VERSION
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg["listen_port"] = port
    cfg["advertise_host"] = advertise or cfg.get("advertise_host") or detect_lan_ip()
    if advertise:
        cfg["advertise_fixed"] = True  # given by the user, so never replaced by a detected one
    cfg["advertise_port"] = port
    merged = sorted(set(cfg.get("peers") or []) | set(peers))
    cfg["peers"] = merged
    cfg.setdefault("sync_interval_seconds", DEFAULT_SYNC_INTERVAL)
    cfg.setdefault("log_level", DEFAULT_LOG_LEVEL)
    cfg.setdefault("max_retries", DEFAULT_MAX_RETRIES)
    cfg.setdefault("retry_backoff_seconds", DEFAULT_RETRY_BACKOFF_SECONDS)
    cfg.setdefault("retention_days", DEFAULT_RETENTION_DAYS)
    cfg.setdefault("retention_keep_per_origin", DEFAULT_RETENTION_KEEP_PER_ORIGIN)
    cfg.setdefault("compress_payloads", DEFAULT_COMPRESS_PAYLOADS)
    return cfg


def enable_new_mesh(name: str | None = None, port: int = DEFAULT_PORT,
                    advertise: str | None = None,
                    peers: list[str] | None = None) -> tuple[dict, int]:
    """Create (or re-affirm) a mesh on this node and backfill local history.

    Public entry point used by the installer and the ``init`` CLI command.
    Reuses the existing mesh id when no new name is supplied.
    """
    existing = load_config()
    if name or not (existing and existing.get("mesh_id")):
        mesh_id = make_mesh_id(name or "mesh")
    else:
        mesh_id = existing["mesh_id"]
    cfg = _new_node_config(mesh_id, port, advertise, peers or [], existing)
    save_config(cfg)
    with _db() as conn:
        ensure_schema(conn)
        emitted = backfill(conn, cfg["node_id"])
    return cfg, emitted


def join_mesh(mesh_id: str, port: int = DEFAULT_PORT, advertise: str | None = None,
              peers: list[str] | None = None) -> tuple[dict, int]:
    """Join an existing mesh by id, preserving node identity and local history.
    Without the address of a peer, the running mesh scans the local subnets."""
    cfg = _new_node_config(mesh_id, port, advertise, peers or [], load_config())
    cfg["find_peers"] = not cfg["peers"]
    save_config(cfg)
    with _db() as conn:
        ensure_schema(conn)
        emitted = backfill(conn, cfg["node_id"])
    return cfg, emitted


def compact_oplog(cfg: dict | None = None, db_path: Path | None = None, dry_run: bool = False) -> dict:
    cfg = normalize_config(cfg or load_config() or {}) or {}
    retention_days = int(cfg.get("retention_days", DEFAULT_RETENTION_DAYS) or 0)
    keep_per_origin = int(cfg.get("retention_keep_per_origin", DEFAULT_RETENTION_KEEP_PER_ORIGIN) or 0)
    if retention_days <= 0:
        return {"deleted": 0, "kept": 0, "dry_run": dry_run, "retention_days": retention_days}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
    with _db(db_path) as conn:
        ensure_schema(conn)
        rows = conn.execute(
            "SELECT event_id, origin_node, created_at, lamport FROM oplog ORDER BY origin_node, lamport"
        ).fetchall()
        by_origin: dict[str, list[tuple[str, str, int]]] = {}
        for event_id, origin, created_at, lamport in rows:
            by_origin.setdefault(origin, []).append((event_id, created_at, lamport))
        delete_ids: list[str] = []
        for origin, events in by_origin.items():
            newer_count = sum(1 for _, created_at, _ in events if created_at >= cutoff)
            if newer_count == 0:
                continue
            old_events = [event for event in events if event[1] < cutoff]
            if not old_events:
                continue
            if keep_per_origin <= 0:
                delete_ids.extend(eid for eid, _, _ in old_events)
                continue
            keep_count = max(0, keep_per_origin - newer_count)
            if keep_count <= 0:
                delete_ids.extend(eid for eid, _, _ in old_events)
                continue
            if len(old_events) > keep_count:
                delete_ids.extend(eid for eid, _, _ in old_events[:-keep_count])
        if dry_run:
            return {"deleted": len(delete_ids), "kept": len(rows) - len(delete_ids), "dry_run": True, "retention_days": retention_days}
        if delete_ids:
            # Remember exactly what was deleted so peers still holding these
            # events cannot re-feed them. A date cutoff would also hide old
            # events this node has never received.
            id_rows = [(event_id,) for event_id in delete_ids]
            conn.executemany(
                "INSERT OR IGNORE INTO oplog_compacted (event_id, origin_node, created_at) "
                "SELECT event_id, origin_node, created_at FROM oplog WHERE event_id = ?",
                id_rows,
            )
            conn.executemany("DELETE FROM oplog WHERE event_id = ?", id_rows)
            conn.commit()
        return {"deleted": len(delete_ids), "kept": len(rows) - len(delete_ids), "dry_run": False, "retention_days": retention_days}


def migrate_mesh_schema(cfg: dict | None = None, db_path: Path | None = None) -> dict:
    cfg = normalize_config(cfg or load_config() or {}) or {}
    save_config(cfg)
    with _db(db_path) as conn:
        machine_id = common.prepare_database(conn)["machine_id"]
        ensure_schema(conn)
        upgrade_oplog(conn, machine_id)
    return {"schema_version": SCHEMA_VERSION, "migrated": True}


def cmd_init(args) -> int:
    cfg, emitted = enable_new_mesh(args.name, args.port, args.advertise, args.peer or [])
    print(f"Mesh initialized.\n  mesh id:   {cfg['mesh_id']}\n  node id:   {cfg['node_id']}")
    print(f"  listen:    {cfg['listen_host']}:{cfg['listen_port']}")
    print(f"  advertise: {cfg['advertise_host']}:{cfg['advertise_port']}")
    print(f"  backfilled {emitted} event(s) from existing history.")
    print("\nShare this mesh id with other nodes so they can join:")
    print(f"  python drachometer_mesh.py join {cfg['mesh_id']} "
          f"--peer {cfg['advertise_host']}:{cfg['advertise_port']}")
    return 0


def cmd_join(args) -> int:
    cfg, emitted = join_mesh(args.mesh_id, args.port, args.advertise, args.peer or [])
    print(f"Joined mesh {cfg['mesh_id']} as node {cfg['node_id']}.")
    print(f"  peers: {', '.join(cfg['peers']) or '(none given; will look for them on the local subnets)'}")
    print(f"  backfilled {emitted} local event(s); they will replicate to peers.")
    return 0


def cmd_import(args) -> int:
    other = Path(args.database)
    if not other.exists():
        print(f"ERROR: {other} does not exist.", file=sys.stderr)
        return 1
    with _db() as conn:
        ensure_schema(conn)
        applied = import_database(conn, other, args.as_label)
    print(f"Imported {applied} new event(s) from {other}.")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    if not cfg:
        print("Mesh is not configured. Run 'init' or 'join' to enable it.")
        return 0
    print(f"enabled:   {bool(cfg.get('enabled'))}")
    print(f"mesh id:   {cfg.get('mesh_id')}")
    print(f"node id:   {cfg.get('node_id')}")
    print(f"listen:    {cfg.get('listen_host')}:{cfg.get('listen_port')}")
    print(f"advertise: {cfg.get('advertise_host')}:{cfg.get('advertise_port')}")
    print(f"version:   {_current_app_version()} (protocol {SCHEMA_VERSION})")
    try:
        with _db() as conn:
            ensure_schema(conn)
            counts = local_origin_counts(conn)
        print(f"oplog:     {sum(counts.values())} event(s) across {len(counts)} origin(s)")
        for origin, count in sorted(counts.items()):
            mine = " (this node)" if origin == cfg.get("node_id") else ""
            print(f"             {origin}: {count}{mine}")
    except sqlite3.Error as exc:
        print(f"oplog:     unavailable ({exc})")
    peers = cfg.get("peers") or []
    print(f"peers:     {len(peers)}")
    for peer in peers:
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", str(cfg.get("mesh_id") or "")), timeout=3.0)
            if not hello.get("ok") and hello.get("mesh_id") != cfg.get("mesh_id"):
                state = "MESH MISMATCH"
            elif _same_version(hello):
                state = "reachable"
            else:
                state = f"NOT SYNCING: runs version {hello.get('app_version') or 'unknown'}"
            print(f"             {peer}: {state}")
        except Exception as exc:
            print(f"             {peer}: unreachable ({exc})")
    metrics = collect_health_metrics(cfg)
    print("health:")
    print(f"  alert: {metrics['alert']}")
    print(f"  peer reachability: {metrics['peer_reachability']['reachable']}/{metrics['peer_reachability']['total']}")
    print(f"  replication lag: {metrics['replication_lag_seconds']}s")
    print(f"  dedupe rate: {metrics['dedupe_rate']}")
    print(f"  conflict rate: {metrics['conflict_rate']}")
    print(f"  failed sync attempts: {metrics['failed_sync_attempts']}")
    return 0


def cmd_compact(args) -> int:
    cfg = load_config()
    if not cfg:
        print("Mesh is not configured.")
        return 0
    summary = compact_oplog(cfg, dry_run=args.dry_run)
    action = "Would delete" if args.dry_run else "Deleted"
    print(f"{action} {summary['deleted']} oplog event(s); {summary['kept']} retained.")
    return 0


def cmd_migrate(args) -> int:
    cfg = load_config()
    if not cfg:
        print("Mesh is not configured.")
        return 0
    result = migrate_mesh_schema(cfg)
    print(f"Mesh schema metadata synchronized to version {result['schema_version']}.")
    return 0


def cmd_new_machine_id(args) -> int:
    identity = common.new_machine_identity()
    common.write_json_atomic(common.MACHINE_PATH, identity)
    print(f"This machine is now {identity['name']} ({identity['machine_id']}).")
    print("Usage recorded so far stays with the old id. Restart the dashboard server to apply.")
    return 0


def cmd_disable(args) -> int:
    cfg = load_config()
    if not cfg:
        print("Mesh is not configured.")
        return 0
    cfg["enabled"] = False
    save_config(cfg)
    print("Mesh disabled. History is preserved; re-enable with 'init' or 'join'.")
    return 0


def cmd_leave(args) -> int:
    cfg = load_config()
    if not (cfg and cfg.get("mesh_id")):
        print("Not a member of any mesh.")
        return 0
    result = leave_mesh()
    print(f"Left mesh {result['left']}. History is preserved; join another with 'join'.")
    return 0


def cmd_discover(args) -> int:
    result = discover_meshes(port=args.port)
    print(f"Scanned {result['scanned_hosts']} host(s) across {len(result['subnets'])} subnet(s): "
          f"{', '.join(result['subnets']) or '(none)'}")
    for m in result["meshes"]:
        marker = " (current)" if m["is_current"] else ""
        print(f"  {m['name']}-{m['suffix']}{marker}: {m['node_count']} node(s)")
        for node in m["nodes"]:
            print(f"      {node['advertise']}")
    for node in result.get("unmatched_nodes", []):
        print(f"  nearby drachometer node: {node['advertise']} (on another mesh)")
    if not result["meshes"] and not result.get("unmatched_nodes"):
        print("No drachometer nodes found.")
    return 0


# --------------------------------------------------------------------------- #
# Self-test: a self-contained, headless two-node replication simulation
# --------------------------------------------------------------------------- #
SELFTEST_MODEL_KEY = "claude-sonnet-4-5"


def run_self_test() -> dict:
    """Simulate a two-node mesh end-to-end and verify it behaves per spec.

    Entirely self-contained and headless: both simulated nodes run the real
    production HTTP handler on ephemeral 127.0.0.1 ports with throwaway
    databases in a temp directory and a throwaway mesh id. Nothing here reads
    or writes the real mesh configuration, the real drachometer database, or
    the real mesh log, so it is safe to run whether mesh is enabled, disabled,
    or unconfigured. Because ``sync_with_peer`` resolves the local database at
    call time through the module global, this should run in a dedicated
    process (the ``self-test`` CLI subcommand) rather than alongside a live
    gossip daemon.

    Every replication step goes over real loopback HTTP using the same
    pull-based anti-entropy gossip the daemon runs, so the checks exercise
    the spec, not a mock of it:

      1. discovery reports only whether a presented id matches, and it matches
         only for the right mesh
      2. the handshake proves node identity; every data endpoint rejects a
         wrong mesh id (403); announce registers the peer (heartbeat)
      3. initial pull-based sync converges both oplogs in both directions
      4. replicated turns project faithfully (tokens + model + machine)
      5. new records emitted mid-test propagate with per-tool counts, while
         the tool inputs stay behind
      6. last-writer-wins: a newer update replaces, a stale one is suppressed
      7. re-syncing applies nothing (content-addressed idempotency)
      8. synthetic ``__dunder__`` session ids never materialize
      9. every stored event's id equals its content hash
     10. an event whose id does not match its payload is refused end-to-end
     11. purged turns live on in the hourly totals, which also replicate
     12. nodes on different versions refuse each other and say who is outdated

    Returns ``{"ok", "passed", "total", "duration_seconds", "checks"}`` where
    each check is ``{"name", "ok", "detail"}``.
    """
    started = time.monotonic()
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": str(detail)})
        log(
            f"self-test check {'passed' if ok else 'FAILED'}: {name}",
            level="info" if ok else "error",
            event="selftest_check",
            check=name,
            detail=str(detail),
        )

    def oplog_ids(db_path: Path) -> list[str]:
        with _db(db_path) as conn:
            return [r[0] for r in conn.execute("SELECT event_id FROM oplog")]

    def turn_row(db_path: Path, session_id: str, turn_id: str = "turn-1"):
        with _db(db_path) as conn:
            return conn.execute(
                """SELECT t.input_tokens, t.output_tokens, t.cache_read_tokens,
                          t.cache_creation_tokens, t.recorded_at, m.model_key
                   FROM turns t LEFT JOIN models m ON t.model_id = m.id
                   WHERE t.session_id = ? AND t.turn_id = ?""",
                (session_id, turn_id),
            ).fetchone()

    global DB_PATH, LOG_PATH, CONFIG_PATH
    old_db_path, old_log_path, old_mesh_path = DB_PATH, LOG_PATH, CONFIG_PATH
    old_machine_path, old_config_path = common.MACHINE_PATH, common.MESH_CONFIG_PATH
    old_runtime = {k: _RUNTIME[k] for k in ("app_version", "refused_peers")}
    tmp = tempfile.TemporaryDirectory(prefix="drach-mesh-selftest-")
    servers: list[_ThreadingHTTPServer] = []
    try:
        tmp_path = Path(tmp.name)
        # Safety net for any stray _db() call: point module globals into the
        # sandbox, never at the real database, log or configuration.
        DB_PATH = tmp_path / "unused.db"
        LOG_PATH = tmp_path / "selftest.log"
        CONFIG_PATH = tmp_path / "mesh.json"
        common.MACHINE_PATH = tmp_path / "machine.json"
        common.MESH_CONFIG_PATH = tmp_path / "mesh.json"
        _RUNTIME.update(app_version="1.0.0", refused_peers={})
        reset_metrics()

        mesh_id = f"selftest-{uuid.uuid4().hex[:8]}"

        def make_node(node_id: str, compress_payloads: bool, version: str = "1.0.0") -> dict:
            db_path = tmp_path / f"{node_id}.db"
            with _db(db_path) as conn:
                common.ensure_base_schema(conn, backfill_model_ids=False)
                ensure_schema(conn)
            cfg = normalize_config({
                "enabled": True,
                "mesh_id": mesh_id,
                "node_id": node_id,
                "listen_host": "127.0.0.1",
                "advertise_host": "127.0.0.1",
                # One node compresses so the gzip response path is exercised;
                # the other answers plain so both transports get coverage.
                "compress_payloads": compress_payloads,
                "log_level": "info",
            })
            registry = _PeerRegistry(cfg)
            handler = _make_mesh_handler(cfg, registry, version, db_path=db_path)
            server = _ThreadingHTTPServer(("127.0.0.1", 0), handler)
            servers.append(server)
            threading.Thread(
                target=server.serve_forever,
                kwargs={"poll_interval": 0.05},
                daemon=True,
            ).start()
            return {
                "node_id": node_id,
                "db": db_path,
                "cfg": cfg,
                "registry": registry,
                "peer": f"127.0.0.1:{server.server_address[1]}",
                "port": server.server_address[1],
            }

        node_a = make_node("selftest-node-a", compress_payloads=True)
        node_b = make_node("selftest-node-b", compress_payloads=False)

        session_a = "aaaaaaaa-1111-4aaa-8aaa-aaaaaaaaaaaa"
        session_b = "bbbbbbbb-2222-4bbb-8bbb-bbbbbbbbbbbb"
        session_c = "cccccccc-3333-4ccc-8ccc-cccccccccccc"

        def seed_turn(node: dict, payload: dict) -> None:
            """Simulate the hook writing a turn (+ one tool call), then the
            content-addressed backfill turning it into oplog events."""
            with _db(node["db"]) as conn:
                model_id = ensure_model_row(conn, payload["model_key"])
                conn.execute(
                    """INSERT INTO turns (session_id, turn_id, recorded_at, stop_reason,
                           input_tokens, output_tokens, cache_read_tokens,
                           cache_creation_tokens, cwd, git_branch, model_id)
                       VALUES (:session_id, :turn_id, :recorded_at, :stop_reason,
                           :input_tokens, :output_tokens, :cache_read_tokens,
                           :cache_creation_tokens, :cwd, :git_branch, :model_id)""",
                    {**payload, "model_id": model_id},
                )
                conn.execute(
                    """INSERT INTO tool_calls (uid, turn_pk, session_id, turn_id,
                           recorded_at, tool_name, tool_input, exit_code, error)
                       VALUES (?, NULL, ?, ?, ?, 'Bash', '{"cmd":"selftest"}', 0, NULL)""",
                    (f"{node['node_id']}-{payload['turn_id']}",
                     payload["session_id"], payload["turn_id"],
                     payload["recorded_at"]),
                )
                backfill(conn, node["node_id"])

        def pull(target: dict, source: dict) -> int:
            # sync_with_peer resolves the *local* side via the module-global
            # DB_PATH: point it at the node being synced for this call.
            global DB_PATH
            DB_PATH = target["db"]
            return sync_with_peer(target["cfg"], source["peer"])

        turn_a1 = {
            "session_id": session_a, "turn_id": "turn-1",
            "recorded_at": "2026-09-29T10:00:00+00:00",
            "stop_reason": "end_turn",
            "input_tokens": 100, "output_tokens": 50,
            "cache_read_tokens": 400, "cache_creation_tokens": 2000,
            "cwd": "/tmp/drach-selftest", "git_branch": "main",
            "model_key": SELFTEST_MODEL_KEY,
        }
        turn_b1 = dict(turn_a1, session_id=session_b,
                       input_tokens=200, output_tokens=80,
                       cache_read_tokens=0, cache_creation_tokens=0)
        seed_turn(node_a, turn_a1)
        seed_turn(node_b, turn_b1)

        # -- 1. discovery: anonymous probes learn nothing ----------------------
        anon = _get_json(node_a["peer"], "/mesh/discover")
        check(
            "discovery_anonymous_probe_leaks_nothing",
            bool(anon.get("ok")) and anon.get("mesh_id_match") is False
            and "mesh_id" not in anon,
            f"anonymous /mesh/discover answered ok with keys {sorted(anon)}",
        )
        probe = probe_discovery("127.0.0.1", node_a["port"], timeout=2.0,
                                mesh_id=mesh_id)
        check(
            "discovery_presented_id_matches",
            bool(probe) and probe.get("mesh_id_match") is True,
            f"presented mesh id matched: {probe}",
        )
        probe_wrong = probe_discovery(
            "127.0.0.1", node_a["port"], timeout=2.0,
            mesh_id=f"stranger-{uuid.uuid4().hex[:8]}",
        )
        check(
            "discovery_foreign_id_reports_no_match",
            bool(probe_wrong) and probe_wrong.get("mesh_id_match") is False
            and "mesh_id" not in probe_wrong,
            f"foreign mesh id probe: {probe_wrong}",
        )

        # -- 2. handshake + per-endpoint mesh-id gate + announce heartbeat -----
        hello = _get_json(node_a["peer"], _mesh_path("/mesh/hello", mesh_id))
        check(
            "handshake_proves_identity",
            hello.get("ok") is True
            and hello.get("node_id") == node_a["node_id"]
            and int(hello.get("schema_version", 0)) == SCHEMA_VERSION,
            f"hello: node_id={hello.get('node_id')!r}, "
            f"schema={hello.get('schema_version')!r}",
        )
        stranger = f"stranger-{uuid.uuid4().hex[:8]}"
        hello_bad = _get_json(node_a["peer"], _mesh_path("/mesh/hello", stranger))
        check(
            "handshake_rejects_wrong_mesh_id",
            hello_bad.get("ok") is False and "node_id" not in hello_bad,
            f"stranger hello: {hello_bad}",
        )

        def expects_403(fn) -> bool:
            try:
                fn()
            except urllib.error.HTTPError as exc:
                return exc.code == 403
            except Exception:
                return False
            return False

        gated = all([
            expects_403(lambda: _get_json(
                node_a["peer"], _mesh_path("/mesh/digest", stranger))),
            expects_403(lambda: _get_json(
                node_a["peer"],
                _mesh_path("/mesh/event-ids", stranger, origin=node_b["node_id"]))),
            expects_403(lambda: _post_json(
                node_a["peer"], "/mesh/events",
                {"mesh_id": stranger, "ids": ["x"]})),
            expects_403(lambda: _post_json(
                node_a["peer"], "/mesh/announce", {"mesh_id": stranger})),
        ])
        check(
            "endpoints_reject_wrong_mesh_id",
            gated,
            "digest, event-ids, events and announce all answered 403 "
            f"for mesh id {stranger!r}",
        )

        ack = _post_json(node_b["peer"], "/mesh/announce",
                         {"mesh_id": mesh_id, "advertise": node_a["peer"]})
        check(
            "announce_heartbeat_registers_peer",
            ack.get("ok") is True and node_a["peer"] in node_b["registry"].all(),
            f"announce ack={ack}, B's registry={node_b['registry'].all()}",
        )

        # -- 3. initial bidirectional sync converges both oplogs ---------------
        applied_a = pull(node_a, node_b)
        applied_b = pull(node_b, node_a)
        ids_a = oplog_ids(node_a["db"])
        ids_b = oplog_ids(node_b["db"])
        check(
            "initial_sync_converges",
            applied_a == 1 and applied_b == 1
            and sorted(ids_a) == sorted(ids_b) and len(ids_a) == 2,
            f"A applied {applied_a}, B applied {applied_b}; "
            f"oplogs hold {len(ids_a)} vs {len(ids_b)} event(s)",
        )
        check(
            "initial_sync_is_bidirectional",
            turn_row(node_a["db"], session_b) is not None
            and turn_row(node_b["db"], session_a) is not None,
            "each node materialized the other node's turn",
        )

        # -- 4. projection fidelity --------------------------------------------
        row = turn_row(node_b["db"], session_a)
        with _db(node_b["db"]) as conn:
            machine = conn.execute(
                "SELECT machine_id FROM turns WHERE session_id = ?", (session_a,)).fetchone()
        check(
            "replicated_turn_matches_source",
            bool(row) and tuple(row[:4]) == (100, 50, 400, 2000)
            and row[5] == SELFTEST_MODEL_KEY and machine == (node_a["node_id"],),
            f"B's replica of A's turn: tokens={tuple(row[:4]) if row else None}, "
            f"model_key={row[5] if row else None!r}, machine={machine}",
        )

        # -- 5. new records propagate mid-flight --------------------------------
        seed_turn(node_a, dict(turn_a1, turn_id="turn-2",
                               recorded_at="2026-09-29T10:01:00+00:00"))
        applied = pull(node_b, node_a)
        with _db(node_b["db"]) as conn:
            counts = conn.execute(
                "SELECT tool_counts FROM turns WHERE session_id = ? AND turn_id = 'turn-2'",
                (session_a,),
            ).fetchone()
            leaked = conn.execute(
                "SELECT COUNT(*) FROM tool_calls WHERE session_id = ?", (session_a,)
            ).fetchone()[0]
        check(
            "new_records_propagate",
            applied == 1 and counts == ('{"Bash":1}',),
            f"B applied {applied} new event(s); tool counts on B: {counts}",
        )
        check(
            "tool_inputs_stay_on_their_machine",
            leaked == 0,
            f"B holds {leaked} of A's tool call(s)",
        )

        # -- 6. last-writer-wins -------------------------------------------------
        with _db(node_a["db"]) as conn:
            conn.execute(
                "UPDATE turns SET output_tokens = 99, recorded_at = ? "
                "WHERE session_id = ? AND turn_id = 'turn-1'",
                ("2026-09-29T10:05:00+00:00", session_a),
            )
            backfill(conn, node_a["node_id"])
        pull(node_b, node_a)
        check(
            "lww_newer_update_wins",
            turn_row(node_b["db"], session_a)[1] == 99,
            "B's turn shows the newer output_tokens (99)",
        )

        stale = turn_payload(dict(turn_a1, output_tokens=11, machine_id=node_a["node_id"],
                                  recorded_at="2026-09-29T09:00:00+00:00"))
        stale_canonical = _canonical(stale)
        stale_id = event_id_for("turn", stale_canonical)
        with _db(node_a["db"]) as conn:
            conn.execute(
                """INSERT INTO oplog
                       (event_id, origin_node, lamport, created_at, entity, op, payload)
                   VALUES (?, ?, ?, ?, 'turn', 'upsert', ?)""",
                (stale_id, node_a["node_id"], _next_lamport(conn),
                 stale["recorded_at"], stale_canonical),
            )
        pull(node_b, node_a)
        check(
            "lww_stale_event_suppressed",
            turn_row(node_b["db"], session_a)[1] == 99
            and stale_id in oplog_ids(node_b["db"]),
            "stale event reached B's oplog but the turn kept the newer values",
        )

        # -- 7. re-sync is a no-op (content-addressed idempotency) ---------------
        applied_a = pull(node_a, node_b)
        applied_b = pull(node_b, node_a)
        check(
            "re_sync_is_idempotent",
            applied_a == 0 and applied_b == 0
            and sorted(oplog_ids(node_a["db"])) == sorted(oplog_ids(node_b["db"])),
            f"second round applied {applied_a}/{applied_b} event(s); "
            "oplogs remain identical",
        )

        # -- 8. synthetic session ids never materialize ---------------------------
        synthetic = turn_payload(dict(turn_a1, session_id="__selftest_synthetic__",
                                      machine_id=node_a["node_id"]))
        with _db(node_a["db"]) as conn:
            emit_event(conn, node_a["node_id"], "turn", synthetic)
        pull(node_b, node_a)
        with _db(node_b["db"]) as conn:
            leaked = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE session_id = '__selftest_synthetic__'"
            ).fetchone()[0]
        check(
            "synthetic_session_never_projects",
            leaked == 0,
            f"reserved __dunder__ session produced {leaked} turn row(s) on B",
        )

        # -- 9. every stored event's id equals its content hash -------------------
        def integrity_violations(db_path: Path) -> list[str]:
            with _db(db_path) as conn:
                return [
                    eid for eid, entity, payload in conn.execute(
                        "SELECT event_id, entity, payload FROM oplog")
                    if eid != event_id_for(entity, payload)
                ]

        violations = integrity_violations(node_a["db"]) \
            + integrity_violations(node_b["db"])
        check(
            "oplog_content_addresses_intact",
            not violations,
            f"verified {len(oplog_ids(node_a['db']))}+"
            f"{len(oplog_ids(node_b['db']))} event id(s) against their payloads",
        )

        # -- 10. a forged event_id is refused end-to-end ---------------------------
        forged_canonical = _canonical(turn_payload(
            dict(turn_a1, session_id=session_c, machine_id=node_a["node_id"])))
        with _db(node_a["db"]) as conn:
            conn.execute(
                """INSERT INTO oplog
                       (event_id, origin_node, lamport, created_at, entity, op, payload)
                   VALUES (?, ?, ?, ?, 'turn', 'upsert', ?)""",
                ("0" * 40, node_a["node_id"], _next_lamport(conn),
                 "2026-09-29T10:06:00+00:00", forged_canonical),
            )
        rejected_before = int(_METRICS.get("rejected") or 0)
        applied = pull(node_b, node_a)
        with _db(node_b["db"]) as conn:
            leaked = conn.execute(
                "SELECT COUNT(*) FROM turns WHERE session_id = ?", (session_c,)
            ).fetchone()[0]
        check(
            "forged_event_rejected_end_to_end",
            applied == 0 and "0" * 40 not in oplog_ids(node_b["db"])
            and leaked == 0 and int(_METRICS.get("rejected") or 0) > rejected_before,
            f"B refused the forged event (applied {applied}, "
            f"{_METRICS.get('rejected')} lifetime rejection(s))",
        )

        # -- 11. hourly totals outlive the turns they were computed from -----------
        with _db(node_a["db"]) as conn:
            common.refresh_hourly_totals(conn, node_a["node_id"])
            conn.execute("DELETE FROM turns")
            conn.execute("DELETE FROM oplog")
        node_d = make_node("selftest-node-d", compress_payloads=False)
        pull(node_d, node_a)
        with _db(node_d["db"]) as conn:
            totals = conn.execute(
                "SELECT SUM(turns), SUM(output_tokens) FROM usage_hourly WHERE machine_id = ?",
                (node_a["node_id"],)).fetchone()
        check(
            "totals_survive_purge",
            totals == (2, 149) and turn_row(node_d["db"], session_a) is None,
            f"a node that joined after the purge sees (turns, output tokens) {totals}",
        )

        # -- 12. a node on another version is refused, and named -------------------
        node_c = make_node("selftest-node-c", compress_payloads=False, version="0.9.0")
        applied = pull(node_b, node_c)
        warning = version_warning() or {"this_machine": {}, "peers": []}
        try:
            _get_json(node_c["peer"], _mesh_path("/mesh/digest", mesh_id))
            status = 200
        except urllib.error.HTTPError as exc:
            status = exc.code
        check(
            "other_versions_are_refused",
            applied == 0 and status == 426
            and [(p["node_id"], p["version"], p["needs_update"]) for p in warning["peers"]]
            == [(node_c["node_id"], "0.9.0", True)]
            and warning["this_machine"].get("needs_update") is False,
            f"digest answered {status}; warning: {warning}",
        )
    except Exception as exc:  # unexpected failure -> report, don't raise
        check("self_test_completed", False, f"unexpected error: {exc!r}")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        DB_PATH, LOG_PATH, CONFIG_PATH = old_db_path, old_log_path, old_mesh_path
        common.MACHINE_PATH, common.MESH_CONFIG_PATH = old_machine_path, old_config_path
        _RUNTIME.update(old_runtime)
        try:
            tmp.cleanup()
        except OSError:
            pass

    passed = sum(1 for c in checks if c["ok"])
    return {
        "ok": bool(checks) and passed == len(checks),
        "passed": passed,
        "total": len(checks),
        "duration_seconds": round(time.monotonic() - started, 2),
        "checks": checks,
    }


def cmd_self_test(args) -> int:
    report = run_self_test()
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for c in report["checks"]:
            print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']} -- {c['detail']}")
        verdict = "PASSED" if report["ok"] else "FAILED"
        print(f"\nMesh self-test {verdict}: "
              f"{report['passed']}/{report['total']} check(s) "
              f"in {report['duration_seconds']:.1f}s")
    return 0 if report["ok"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drachometer_mesh.py",
        description="Mesh replication for drachometer (LAN/VM only).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create a new mesh on this node.")
    p_init.add_argument("--name", help="Human label for the mesh (e.g. 'home').")
    p_init.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_init.add_argument("--advertise", help="Advertise host/IP peers use to reach this node.")
    p_init.add_argument("--peer", action="append", help="Seed peer HOST:PORT (repeatable).")
    p_init.set_defaults(func=cmd_init)

    p_join = sub.add_parser("join", help="Join an existing mesh by its id.")
    p_join.add_argument("mesh_id", help="The mesh id to join (e.g. 'home-a1b2c3d4').")
    p_join.add_argument("--peer", action="append", help="Seed peer HOST:PORT (repeatable).")
    p_join.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_join.add_argument("--advertise", help="Advertise host/IP peers use to reach this node.")
    p_join.set_defaults(func=cmd_join)

    p_import = sub.add_parser("import", help="Merge records from another database file.")
    p_import.add_argument("database", help="Path to another drachometer.db to merge in.")
    p_import.add_argument("--as", dest="as_label", help="Synthetic origin label for the import.")
    p_import.set_defaults(func=cmd_import)

    p_status = sub.add_parser("status", help="Show mesh configuration and peer reachability.")
    p_status.set_defaults(func=cmd_status)

    p_compact = sub.add_parser("compact", help="Compact old oplog history using the retention policy.")
    p_compact.add_argument("--dry-run", action="store_true", help="Report what would be deleted without modifying the database.")
    p_compact.set_defaults(func=cmd_compact)

    p_migrate = sub.add_parser("migrate", help="Refresh mesh schema metadata and rejoin healthy state.")
    p_migrate.set_defaults(func=cmd_migrate)

    sub.add_parser(
        "new-machine-id",
        help="Give this machine its own id, if it is a clone of another mesh member.",
    ).set_defaults(func=cmd_new_machine_id)

    sub.add_parser("disable", help="Disable mesh replication (history preserved)." ).set_defaults(func=cmd_disable)

    sub.add_parser("leave", help="Leave the current mesh (history preserved)." ).set_defaults(func=cmd_leave)

    p_discover = sub.add_parser("discover", help="Scan local subnets for reachable mesh networks.")
    p_discover.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_discover.set_defaults(func=cmd_discover)

    p_selftest = sub.add_parser(
        "self-test",
        help="Simulate a two-node mesh in a sandbox and verify replication behavior.",
    )
    p_selftest.add_argument(
        "--json", action="store_true",
        help="Print the machine-readable report instead of the human summary.",
    )
    p_selftest.set_defaults(func=cmd_self_test)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
