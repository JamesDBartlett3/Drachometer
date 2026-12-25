#!/usr/bin/env python3
"""Mesh replication for drachometer (phase 1).

Append-only, event-sourced replication for trusted LAN/VM networks. Every local
write to ``turns`` or ``tool_calls`` emits an immutable event into an ``oplog``
table, keyed by a *content hash* so applying the same event any number of times
is a no-op. Nodes gossip over plain stdlib HTTP using pull-based anti-entropy
(compare per-origin digests, fetch the events you are missing): no broker, no
third-party dependencies. Every round, each node also re-announces itself to
every peer it knows (a heartbeat) and, once a peer has been unreachable for a
few rounds, rescans the subnet it used to live on -- together these recover a
peer whose address changed, whichever side can still reach the other.

Scope is deliberately limited to LAN/VM networks. Most mesh endpoints require
callers to present the mesh identifier (``<name>-<8 hex>``), which acts only
as a lightweight shared-secret gate to prevent accidental or casual
cross-mesh merges on a shared LAN (coworkers, roommates). Discovery keeps one
anonymous, read-only probe that answers yes/no for a *presented* mesh id but
never reveals which mesh a node belongs to, so a stranger scanning the LAN
cannot harvest mesh ids. This is **not** robust authentication and there is
still no TLS, so do not expose mesh ports to the public internet.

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
import json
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
)

CLAUDE_DIR = Path.home() / ".claude"
DB_PATH = CLAUDE_DIR / "drachometer.db"
CONFIG_PATH = CLAUDE_DIR / "drachometer-mesh.json"
LOG_PATH = CLAUDE_DIR / "drachometer-mesh.log"

SCHEMA_VERSION = 1          # replication payload/protocol version (handshake-checked)
DEFAULT_PORT = 9874
DEFAULT_SYNC_INTERVAL = 15  # seconds between gossip rounds
FETCH_BATCH = 200           # max event ids fetched per request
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

# Serializes oplog application *within* this process; WAL + busy_timeout handle
# cross-process contention (the hook writes from a separate process).
_APPLY_LOCK = threading.Lock()
_METRICS_LOCK = threading.Lock()
_METRICS = {
    "dedupes": 0,
    "conflicts": 0,
    "rejected": 0,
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
    "app_version": "",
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
    normalized.setdefault("schema_version", SCHEMA_VERSION)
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
        return normalize_config(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def save_config(cfg: dict) -> None:
    payload = normalize_config(cfg)
    if payload is None:
        return
    CONFIG_PATH.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def is_enabled() -> bool:
    cfg = load_config()
    return bool(cfg and cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id"))


def make_mesh_id(name: str) -> str:
    """``<sanitized-name>-<8 hex>`` -- a human label plus an 8-char GUID suffix."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "mesh").strip().lower()).strip("-") or "mesh"
    return f"{slug}-{uuid.uuid4().hex[:8]}"


def detect_lan_ip() -> str:
    """Best-effort primary LAN IPv4 (no packets are actually sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("203.0.113.1", 9))  # TEST-NET-3; routing lookup only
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
    conn.execute(
        "INSERT OR IGNORE INTO mesh_meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.execute(
        "UPDATE mesh_meta SET value = ? WHERE key = 'schema_version' AND value IS NULL",
        (str(SCHEMA_VERSION),),
    )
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
            "failed_sync_attempts": 0,
            "last_sync_at": None,
            "last_sync_peer": None,
            "last_sync_applied": 0,
            "last_sync_latency_ms": 0.0,
        })


def collect_health_metrics(cfg: dict | None = None, db_path: Path | None = None) -> dict:
    cfg = normalize_config(cfg or load_config() or {}) or {}
    peers = cfg.get("peers") or []
    reachable = 0
    mesh_id = cfg.get("mesh_id")
    for peer in peers:
        if not mesh_id:
            continue
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", mesh_id), timeout=1.0)
        except Exception:
            continue
        if not hello.get("ok"):
            continue
        reachable += 1
    with _db(db_path) as conn:
        ensure_schema(conn)
        counts = local_origin_counts(conn)
    with _METRICS_LOCK:
        metrics = dict(_METRICS)
    metrics["peer_reachability"] = {"reachable": reachable, "total": len(peers)}
    metrics["oplog_event_count"] = sum(counts.values())
    metrics["oplog_origin_count"] = len(counts)
    metrics["schema_version"] = cfg.get("schema_version", SCHEMA_VERSION)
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
    if metrics["failed_sync_attempts"]:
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
    """
    canonical = _canonical(payload)
    eid = event_id_for(entity, canonical)
    conn.execute(
        """INSERT OR IGNORE INTO oplog
               (event_id, origin_node, lamport, created_at, entity, op, payload)
           VALUES (?, ?, ?, ?, ?, 'upsert', ?)""",
        (eid, origin_node, _next_lamport(conn), datetime.now(timezone.utc).isoformat(),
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
    }


def tool_call_payload(row: dict) -> dict:
    return {
        "uid": row.get("uid"),
        "session_id": row.get("session_id"),
        "turn_id": row.get("turn_id"),
        "recorded_at": row.get("recorded_at"),
        "tool_name": row.get("tool_name"),
        "tool_input": row.get("tool_input"),
        "exit_code": row.get("exit_code"),
        "error": row.get("error"),
    }


def is_synthetic_session(session_id: str | None) -> bool:
    """True for reserved test/internal session ids (e.g. '__install_test__').

    Real Claude Code session ids are UUIDs; this dunder convention lets any
    smoke test or manual debugging probe opt out of replication just by naming
    its session_id this way. Checked both when emitting (so this node never
    replicates one out) and when projecting an incoming event (so a synthetic
    id already sitting in a peer's oplog -- or this node's own history -- can
    never be materialized into turns/tool_calls, no matter how many times it
    gets synced).
    """
    session_id = session_id or ""
    return session_id.startswith("__") and session_id.endswith("__")


# --------------------------------------------------------------------------- #
# Event application (idempotent projection into base tables)
# --------------------------------------------------------------------------- #
def _project_turn(conn: sqlite3.Connection, p: dict) -> bool:
    if is_synthetic_session(p.get("session_id")):
        return False
    model_id = ensure_model_row(conn, p.get("model_key"))
    existing = conn.execute(
        "SELECT recorded_at FROM turns WHERE session_id = ? AND turn_id = ?",
        (p.get("session_id"), p.get("turn_id")),
    ).fetchone()
    if existing and existing[0] and p.get("recorded_at") and existing[0] > p.get("recorded_at"):
        _record_metric("conflicts")
        log(
           "turn conflict suppressed by deterministic LWW rule",
           level="warning",
           event="conflict",
           entity="turn",
           session_id=p.get("session_id"),
           turn_id=p.get("turn_id"),
        )
        return False
    # Last-writer-wins on recorded_at: only overwrite an existing turn when the
    # incoming event is at least as recent (sessions are single-node, so this
    # only matters for the rare re-log of the same (session_id, turn_id)).
    conn.execute(
        """INSERT INTO turns (
               session_id, turn_id, recorded_at, stop_reason,
               input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
               cwd, git_branch, model_id
           ) VALUES (
               :session_id, :turn_id, :recorded_at, :stop_reason,
               :input_tokens, :output_tokens, :cache_read_tokens, :cache_creation_tokens,
               :cwd, :git_branch, :model_id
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
               model_id              = excluded.model_id
           WHERE excluded.recorded_at >= turns.recorded_at""",
        {**p, "model_id": model_id},
    )
    return True


def _project_tool_call(conn: sqlite3.Connection, p: dict) -> bool:
    if is_synthetic_session(p.get("session_id")):
        return False
    # Resolve the local turn primary key from the global natural key. May be
    # NULL if the parent turn has not replicated yet; queries can still join on
    # (session_id, turn_id), which is carried on every tool_call row.
    turn_pk = conn.execute(
        "SELECT id FROM turns WHERE session_id = ? AND turn_id = ?",
        (p.get("session_id"), p.get("turn_id")),
    ).fetchone()
    uid = p.get("uid")
    if uid:
        existing = conn.execute("SELECT 1 FROM tool_calls WHERE uid = ?", (uid,)).fetchone()
        if existing:
           _record_metric("dedupes")
           log("tool_call duplicate suppressed", level="debug", event="dedupe", entity="tool_call", uid=uid)
           return False
    cur = conn.execute(
        """INSERT INTO tool_calls (
               uid, turn_pk, session_id, turn_id, recorded_at,
               tool_name, tool_input, exit_code, error
           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(uid) DO NOTHING""",
        (
           p.get("uid"), turn_pk[0] if turn_pk else None,
           p.get("session_id"), p.get("turn_id"), p.get("recorded_at"),
           p.get("tool_name"), p.get("tool_input"), p.get("exit_code"), p.get("error"),
        ),
    )
    return cur.rowcount > 0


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


# NOT NULL string keys each entity's projection inserts. Values beyond these
# (token counts, optional text fields) only need to be JSON scalars to be
# storable/projectable.
_PAYLOAD_REQUIRED_STR: dict[str, set[str]] = {
    "turn": {"session_id", "turn_id", "recorded_at"},
    "tool_call": {"session_id", "turn_id", "recorded_at"},
}
_SCALAR_TYPES = (str, int, float, bool)


def _payload_is_well_typed(entity: str, payload: dict) -> bool:
    """Cheap structural check before the oplog insert.

    A hash-valid event can still carry wrong-typed payload fields (a buggy or
    version-mismatched peer): a dict/list/None where the projection expects a
    string raises deep inside the sqlite write and used to roll back the whole
    sync batch. Scalars-only, plus the NOT NULL string keys ``entity`` needs.
    """
    required = _PAYLOAD_REQUIRED_STR.get(entity)
    if required is not None:
        for key in required:
            if not isinstance(payload.get(key), str):
                return False
    return all(
        isinstance(value, _SCALAR_TYPES) or value is None
        for value in payload.values()
    )


def apply_event(conn: sqlite3.Connection, ev: dict) -> bool:
    """Store a (possibly remote) event and project it. Returns True if new.

    Idempotent: the oplog primary key drops duplicates, so a replayed or
    re-gossiped event is silently ignored.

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
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return _reject_event(ev, "malformed envelope")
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
    if not _payload_is_well_typed(entity, payload):
        return _reject_event(ev, "payload field types invalid")
    canonical = _canonical(payload)
    cur = conn.execute(
        """INSERT OR IGNORE INTO oplog
               (event_id, origin_node, lamport, created_at, entity, op, payload)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (event_id, origin_node, lamport, created_at,
         entity, op, canonical),
    )
    if cur.rowcount == 0:
        _record_metric("dedupes")
        log(
            "event duplicate suppressed",
            level="debug",
            event="dedupe",
            entity=ev.get("entity"),
            event_id=ev.get("event_id"),
        )
        return False
    projected = True
    try:
        if entity == "turn":
            projected = _project_turn(conn, payload)
        elif entity == "tool_call":
            projected = _project_tool_call(conn, payload)
    except Exception as exc:
        # One bad event must not roll back the whole sync batch: the oplog
        # insert above stands (so the event is never re-fetched), only the
        # projection into turns/tool_calls is skipped.
        log(
            "event projection failed; kept in oplog, projection skipped",
            level="warning",
            event="projection_error",
            entity=entity,
            event_id=event_id,
            error=str(exc),
        )
        projected = False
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


def origin_fingerprints(conn: sqlite3.Connection) -> dict[str, str]:
    """Hash of the exact set of event ids held for each origin.

    Counts cannot say whether a peer has something we lack once either side
    deletes events (retention, compaction): the counts drop, or stay equal
    while the contents differ. Equal fingerprints mean equal sets.
    """
    digests: dict = {}
    for origin, event_id in conn.execute(
        "SELECT origin_node, event_id FROM oplog ORDER BY event_id"
    ):
        digests.setdefault(origin, hashlib.sha256()).update(f"{event_id}\n".encode("utf-8"))
    return {origin: digest.hexdigest() for origin, digest in digests.items()}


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
COMPACTION_WATERMARK_KEY = "compaction_watermark"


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
def backfill(conn: sqlite3.Connection, origin_node: str) -> int:
    """Synthesize events for every existing local turn/tool_call. Idempotent."""
    ensure_schema(conn)
    emitted = 0
    for row in conn.execute(
        """SELECT t.session_id, t.turn_id, t.recorded_at, t.stop_reason,
                  t.input_tokens, t.output_tokens, t.cache_read_tokens,
                  t.cache_creation_tokens, t.cwd, t.git_branch, m.model_key
           FROM turns t LEFT JOIN models m ON t.model_id = m.id"""
    ).fetchall():
        keys = ["session_id", "turn_id", "recorded_at", "stop_reason",
                "input_tokens", "output_tokens", "cache_read_tokens",
                "cache_creation_tokens", "cwd", "git_branch", "model_key"]
        emit_event(conn, origin_node, "turn", turn_payload(dict(zip(keys, row))))
        emitted += 1
    conn.execute(
        "UPDATE tool_calls SET uid = lower(hex(randomblob(16))) WHERE uid IS NULL OR uid = ''"
    )
    for row in conn.execute(
        """SELECT uid, session_id, turn_id, recorded_at, tool_name, tool_input,
                  exit_code, error FROM tool_calls"""
    ).fetchall():
        keys = ["uid", "session_id", "turn_id", "recorded_at", "tool_name",
                "tool_input", "exit_code", "error"]
        emit_event(conn, origin_node, "tool_call", tool_call_payload(dict(zip(keys, row))))
        emitted += 1
    conn.commit()
    return emitted


def import_database(conn: sqlite3.Connection, other_db: Path, label: str | None) -> int:
    """Merge records from an independently-created database into this one.

    If the foreign database already has an oplog (it was mesh-enabled), its
    events are applied verbatim, preserving their original origins. Otherwise we
    synthesize events from its turns/tool_calls under a stable synthetic origin
    so re-importing the same file stays idempotent.
    """
    ensure_schema(conn)
    src = sqlite3.connect(f"file:{other_db}?mode=ro", uri=True)
    try:
        applied = 0
        has_oplog = src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='oplog'"
        ).fetchone()
        if has_oplog:
            cols = "event_id, origin_node, lamport, created_at, entity, op, payload"
            with _APPLY_LOCK:
                for row in src.execute(f"SELECT {cols} FROM oplog").fetchall():
                    ev = dict(zip(cols.replace(" ", "").split(","), row))
                    if apply_event(conn, ev):
                        applied += 1
                conn.commit()
            return applied

        # No oplog: derive a stable synthetic origin for the foreign rows.
        origin = label or f"import-{hashlib.sha256(str(other_db.resolve()).encode()).hexdigest()[:8]}"
        src_model = {
            mid: key for mid, key in src.execute("SELECT id, model_key FROM models")
        } if src.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='models'"
        ).fetchone() else {}
        with _APPLY_LOCK:
            for row in src.execute(
                """SELECT session_id, turn_id, recorded_at, stop_reason, input_tokens,
                          output_tokens, cache_read_tokens, cache_creation_tokens,
                          cwd, git_branch, model_id FROM turns"""
            ).fetchall():
                keys = ["session_id", "turn_id", "recorded_at", "stop_reason",
                        "input_tokens", "output_tokens", "cache_read_tokens",
                        "cache_creation_tokens", "cwd", "git_branch", "model_id"]
                d = dict(zip(keys, row))
                d["model_key"] = src_model.get(d.pop("model_id"))
                p = turn_payload(d)
                before = conn.total_changes
                emit_event(conn, origin, "turn", p)  # INSERT OR IGNORE
                if conn.total_changes > before:      # count only new events
                    applied += 1
                _project_turn(conn, p)
            tc_cols = [r[1] for r in src.execute("PRAGMA table_info(tool_calls)")]
            uid_expr = "uid" if "uid" in tc_cols else "lower(hex(randomblob(16)))"
            for row in src.execute(
                f"""SELECT {uid_expr}, session_id, turn_id, recorded_at, tool_name,
                           tool_input, exit_code, error FROM tool_calls"""
            ).fetchall():
                keys = ["uid", "session_id", "turn_id", "recorded_at", "tool_name",
                        "tool_input", "exit_code", "error"]
                p = tool_call_payload(dict(zip(keys, row)))
                if not p["uid"]:
                    p["uid"] = uuid.uuid4().hex
                before = conn.total_changes
                emit_event(conn, origin, "tool_call", p)  # INSERT OR IGNORE
                if conn.total_changes > before:           # count only new events
                    applied += 1
                _project_tool_call(conn, p)
            conn.commit()
        return applied
    finally:
        src.close()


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
        self._cfg = cfg
        self._peers = set(cfg.get("peers") or [])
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
            self._cfg["peers"] = sorted(self._peers)
        try:
            save_config(self._cfg)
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
            if use_gzip and accepts_gzip:
                self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _mesh_authorized(self, presented_mesh_id: str | None) -> bool:
            return bool(presented_mesh_id) and presented_mesh_id == cfg.get("mesh_id")

        def _require_mesh_id(self, presented_mesh_id: str | None) -> bool:
            if self._mesh_authorized(presented_mesh_id):
                return True
            self._send_json({"error": "mesh mismatch"}, status=403)
            return False

        def do_GET(self):  # noqa: N802
            path, _, query = self.path.partition("?")
            params = dict(urllib.parse.parse_qsl(query, keep_blank_values=True))
            if path == "/mesh/discover":
                # Anonymous discovery probe. Deliberately reveals nothing about
                # which mesh this node belongs to: a caller who already knows
                # the mesh id gets a yes/no match answer (enough for subnet
                # rediscovery and for verifying a peer before joining), but a
                # stranger scanning the LAN cannot harvest mesh ids -- and the
                # mesh id is the only gate on every other endpoint.
                presented = params.get("mesh_id")
                self._send_json({
                    "ok": bool(cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id")),
                    "mesh_id_match": bool(
                        presented and presented == cfg.get("mesh_id")
                    ),
                    "schema_version": int(cfg.get("schema_version", SCHEMA_VERSION)),
                })
            elif path == "/mesh/hello":
                if not self._mesh_authorized(params.get("mesh_id")):
                    self._send_json({"ok": False, "mesh_id_match": False})
                    return
                self._send_json({
                    "ok": True,
                    "mesh_id_match": True,
                    "node_id": cfg["node_id"],
                    "schema_version": int(cfg.get("schema_version", SCHEMA_VERSION)),
                    "app_version": app_version,
                    "migration_note": "upgrade both nodes to the same release and re-run 'python drachometer_mesh.py migrate' if schema versions differ",
                })
            elif path == "/mesh/digest":
                if not self._require_mesh_id(params.get("mesh_id")):
                    return
                with _db(db_path) as conn:
                    origins = local_origin_counts(conn)
                    fingerprints = origin_fingerprints(conn)
                self._send_json({
                    "schema_version": SCHEMA_VERSION,
                    "origins": origins,
                    "fingerprints": fingerprints,
                })
            elif path == "/mesh/event-ids":
                if not self._require_mesh_id(params.get("mesh_id")):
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
                if not self._require_mesh_id(body.get("mesh_id")):
                    return
                ids = body.get("ids") or []
                qmarks = ",".join("?" * len(ids))
                events = []
                if ids:
                    with _db(db_path) as conn:
                        # ORDER BY lamport: within a batch, a turn event applies
                        # before the tool_calls that reference it, so the
                        # projected tool_calls link to their turn via turn_pk.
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
                if not self._require_mesh_id(body.get("mesh_id")):
                    return
                # Receiving end of the heartbeat in _announce().
                advertise = body.get("advertise")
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
    allow_reuse_address = True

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
        f"http://{peer}{path}", headers={"Accept-Encoding": "gzip"}, method="GET"
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(_decode_response(resp).decode("utf-8"))


def _post_json(peer: str, path: str, body: dict, timeout: float = 10.0) -> dict:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"http://{peer}{path}", data=data,
        headers={"Content-Type": "application/json", "Accept-Encoding": "gzip"}, method="POST",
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
    """Pull every event this node is missing from one peer. Returns count applied."""
    cfg = normalize_config(cfg) or {}
    expected_schema = int(cfg.get("schema_version", SCHEMA_VERSION))
    attempts = int(cfg.get("max_retries", DEFAULT_MAX_RETRIES)) + 1
    backoff = float(cfg.get("retry_backoff_seconds", DEFAULT_RETRY_BACKOFF_SECONDS))
    started = time.monotonic()
    for attempt in range(1, attempts + 1):
        try:
            hello = _get_json(peer, _mesh_path("/mesh/hello", cfg["mesh_id"]))
            if not hello.get("ok"):
                log(
                    "skip peer due to mesh id mismatch",
                    level="warning",
                    event="mesh_mismatch",
                    peer=peer,
                    local_mesh_id=cfg.get("mesh_id"),
                )
                return 0
            remote_schema = int(hello.get("schema_version", 0))
            if remote_schema != expected_schema:
                log(
                    "skip peer due to schema version mismatch",
                    level="warning",
                    event="schema_mismatch",
                    peer=peer,
                    remote_schema=remote_schema,
                    local_schema=expected_schema,
                    migration_note="upgrade both nodes to the same release and re-run 'python drachometer_mesh.py migrate'",
                )
                return 0

            remote = _get_json(peer, _mesh_path("/mesh/digest", cfg["mesh_id"]))
            with _db() as conn:
                local_fingerprints = origin_fingerprints(conn)
                watermark = compaction_watermark(conn)
            remote_fingerprints = remote.get("fingerprints") or {}
            applied = 0
            for origin, remote_count in (remote.get("origins") or {}).items():
                # Releases up to 0.0.5 send only counts; a changed count is
                # then the best available sign that there is something new.
                theirs = remote_fingerprints.get(origin) or f"count:{remote_count}"
                ours = local_fingerprints.get(origin)
                settled_key = (str(DB_PATH), peer, origin)
                if theirs == ours or _SETTLED.get(settled_key) == (theirs, ours):
                    continue
                applied_before = applied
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
                    with _APPLY_LOCK, connect() as conn:
                        for ev in events:
                            if watermark and isinstance(ev, dict) \
                                    and str(ev.get("created_at") or "") <= watermark:
                                continue  # the peer predates `since`; stay purged
                            if apply_event(conn, ev):
                                applied += 1
                        conn.commit()
                if applied == applied_before:
                    _SETTLED[settled_key] = (theirs, ours)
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
                return 0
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
    mesh_id = cfg.get("mesh_id")
    try:
        found = discover_meshes(port=port, subnets=[subnet])
    except Exception as exc:
        log(f"rediscovery scan error for {peer}: {exc}", level="warning")
        return
    known = set(registry.all())
    for entry in found.get("meshes", []):
        if entry.get("mesh_id") != mesh_id:
            continue
        for node in entry.get("nodes", []):
            advertise = node.get("advertise")
            if advertise and advertise not in known:
                registry.add(advertise)
                log(f"rediscovered peer {advertise} on {subnet} (was looking for {peer})")


def _announce(cfg: dict, registry: _PeerRegistry) -> None:
    """Heartbeat: called every gossip round to push our current address to every
    peer we already know. We are the one initiating the connection, so this
    recovers a peer that can no longer reach us (e.g. our address changed)
    even though that peer's own outbound attempts to us keep failing --
    its inability to reach us is irrelevant, since we're the one reaching it."""
    advertise = f"{cfg.get('advertise_host')}:{cfg.get('advertise_port', DEFAULT_PORT)}"
    for peer in registry.all():
        try:
            _post_json(peer, "/mesh/announce",
                       {"mesh_id": cfg["mesh_id"], "node_id": cfg["node_id"],
                        "advertise": advertise}, timeout=5.0)
        except Exception as exc:
            log(f"announce error {peer}: {exc}")


def start_mesh(app_version: str = "", db_path: Path | None = None, inherited_socket: int | None = None) -> bool:
    """Start the mesh HTTP server and gossip daemon if mesh is enabled.

    Returns True if mesh was started. Safe to call from the dashboard server; all
    work happens on daemon threads. Any previously-running mesh (started in this
    process) is stopped first so create/join/leave can reconfigure at runtime.
    """
    cfg = load_config()
    if not (cfg and cfg.get("enabled") and cfg.get("mesh_id") and cfg.get("node_id")):
        return False

    stop_mesh()  # tear down any prior in-process mesh before rebinding

    with _db(db_path) as conn:
        ensure_schema(conn)
        seed_prop_ids = _existing_propagation_ids(conn, cfg["node_id"])

    registry = _PeerRegistry(cfg)
    host = cfg.get("listen_host", "0.0.0.0")
    port = int(cfg.get("listen_port", DEFAULT_PORT))
    handler = _make_mesh_handler(cfg, registry, app_version, db_path)
    try:
        server = _ThreadingHTTPServer((host, port), handler, inherited_socket=inherited_socket)
    except OSError as exc:
        log(f"mesh server bind failed on {host}:{port}: {exc}")
        return False

    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"mesh server listening on {host}:{port} (mesh_id={cfg['mesh_id']})")

    stop_event = threading.Event()
    with _RUNTIME_LOCK:
        _RUNTIME["server"] = server
        _RUNTIME["stop_event"] = stop_event
        _RUNTIME["app_version"] = app_version
        _RUNTIME["started_at"] = time.time()
        _RUNTIME["active_peers"] = {}
        _RUNTIME["prop_seconds"] = deque(maxlen=PROPAGATION_WINDOW)
        _RUNTIME["prop_recorded"] = seed_prop_ids
        _RUNTIME["peer_fail_counts"] = {}
        _RUNTIME["peer_last_rediscovery"] = {}

    def _daemon():
        interval = int(cfg.get("sync_interval_seconds", DEFAULT_SYNC_INTERVAL))
        while not stop_event.is_set():
            _announce(cfg, registry)  # heartbeat: re-registers us with every known peer
            sync_round(cfg, registry)
            stop_event.wait(interval)

    threading.Thread(target=_daemon, daemon=True).start()
    return True


def stop_mesh() -> bool:
    """Stop the in-process mesh server and gossip daemon, if running.

    Returns True if something was stopped. Replication history is untouched.
    """
    with _RUNTIME_LOCK:
        server = _RUNTIME.get("server")
        stop_event = _RUNTIME.get("stop_event")
        _RUNTIME["server"] = None
        _RUNTIME["stop_event"] = None
        _RUNTIME["started_at"] = None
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
        return True
    return False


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
    hosts: list[str] = []
    for cidr in subnets:
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        for host in net.hosts():
            hosts.append(str(host))
            if len(hosts) >= cap:
                return hosts
    return hosts


def probe_discovery(host: str, port: int = DEFAULT_PORT,
                    timeout: float = DISCOVERY_TIMEOUT,
                    mesh_id: str | None = None) -> dict | None:
    """Probe a host with the anonymous discovery endpoint.

    The response never contains a mesh id; when ``mesh_id`` is supplied it is
    presented as a candidate and a positive ``mesh_id_match`` proves the host
    belongs to that mesh (the caller already knows the id, so echoing it back
    is harmless). Returns None for unreachable hosts or non-drachometer
    services.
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
    result = {
        "advertise": f"{host}:{port}",
        "mesh_id_match": bool(answer.get("mesh_id_match")),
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
    ``unmatched_nodes`` *without* a mesh id -- the discovery endpoint is
    anonymous, so a scan can never harvest other meshes' identities. The result
    is cached for the live-status endpoint so the header indicator can list
    nearby nodes without re-scanning every poll.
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
        if not hello.get("ok"):
            continue
        active[peer] = {"last_seen": now, "node_id": hello.get("node_id")}
        try:
            ids = _get_json(
                peer, _mesh_path("/mesh/event-ids", mesh_id, origin=node_id), timeout=3.0
            ).get("ids", [])
            peer_has[peer] = set(ids)
        except Exception:
            peer_has[peer] = set()
    with _RUNTIME_LOCK:
        _RUNTIME["active_peers"] = active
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
    _record_propagations(rows, peer_has, now)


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
            out.append({"advertise": advertise, "node_id": info.get("node_id")})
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
    unmatched = []
    if last_scan:
        unmatched = list(last_scan.get("unmatched_nodes") or [])
    return {
        "available": True,
        "enabled": enabled,
        "running": running,
        "mesh_id": cfg.get("mesh_id") if enabled else None,
        "node_id": cfg.get("node_id") if enabled else None,
        "mesh_name": (cfg.get("mesh_id") or "").rpartition("-")[0] if enabled else None,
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
        "listen_host": cfg.get("listen_host", "0.0.0.0"),
        "listen_port": int(cfg.get("listen_port", DEFAULT_PORT)),
        # What other nodes should be told to reach us: the advertise address
        # pairs with the mesh id in the share string the dashboard copies.
        "lan_ip": detect_lan_ip(),
        "advertise": f"{cfg.get('advertise_host') or detect_lan_ip()}:"
                     f"{cfg.get('advertise_port', DEFAULT_PORT)}",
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
    cfg = load_config()
    if not cfg:
        return {"ok": False, "error": "mesh is not configured"}
    if host not in {None, "", "0.0.0.0", "127.0.0.1"} and host not in {
        ip for ip, _ in list_local_interfaces()
    }:
        return {"ok": False, "error": f"not a local interface address: {host}"}
    cfg["listen_host"] = host or "0.0.0.0"
    previous_advertise = cfg.get("advertise_host")
    cfg["advertise_host"] = _advertise_for_listen(cfg["listen_host"], previous_advertise)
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
def leave_mesh() -> dict:
    """Leave the current mesh: stop replicating and clear the mesh identity.

    History (oplog + base tables) is preserved. The stable ``node_id`` is kept so
    re-joining later reuses the same identity. Only one mesh can be joined at a
    time, so leaving fully clears ``mesh_id`` and configured peers.
    """
    stop_mesh()
    cfg = load_config() or {}
    left = cfg.get("mesh_id")
    cfg["enabled"] = False
    cfg["mesh_id"] = None
    cfg["peers"] = []
    save_config(cfg)
    with _RUNTIME_LOCK:
        _RUNTIME["prop_seconds"] = deque(maxlen=PROPAGATION_WINDOW)
        _RUNTIME["prop_recorded"] = set()
        _RUNTIME["active_peers"] = {}
    log(f"left mesh {left}")
    return {"left": left}


def _current_app_version() -> str:
    with _RUNTIME_LOCK:
        return _RUNTIME.get("app_version") or ""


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
    cfg["enabled"] = True
    cfg["node_id"] = cfg.get("node_id") or uuid.uuid4().hex   # stable across re-runs
    cfg["mesh_id"] = mesh_id
    cfg["schema_version"] = SCHEMA_VERSION
    cfg.setdefault("listen_host", "0.0.0.0")
    cfg["listen_port"] = port
    cfg["advertise_host"] = advertise or cfg.get("advertise_host") or detect_lan_ip()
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
    """Join an existing mesh by id, preserving node identity and local history."""
    cfg = _new_node_config(mesh_id, port, advertise, peers or [], load_config())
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
    cfg["schema_version"] = SCHEMA_VERSION
    save_config(cfg)
    with _db(db_path) as conn:
        ensure_schema(conn)
        conn.execute(
            "INSERT OR REPLACE INTO mesh_meta(key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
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
    print(f"  peers: {', '.join(cfg['peers']) or '(none yet)'}")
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
    print(f"schema:    {cfg.get('schema_version', SCHEMA_VERSION)}")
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
            ok = "reachable" if hello.get("ok") else "MESH MISMATCH"
            print(f"             {peer}: {ok}")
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
        print(f"  nearby drachometer node: {node['advertise']} (mesh id not disclosed)")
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

      1. discovery probes never reveal a mesh id; a presented id matches
         only for the right mesh
      2. the handshake proves node identity; every data endpoint rejects a
         wrong mesh id (403); announce registers the peer (heartbeat)
      3. initial pull-based sync converges both oplogs in both directions
      4. replicated turns project faithfully (tokens + model resolution)
      5. new records emitted mid-test propagate, with tool_calls linked
      6. last-writer-wins: a newer update replaces, a stale one is suppressed
      7. re-syncing applies nothing (content-addressed idempotency)
      8. synthetic ``__dunder__`` session ids never materialize
      9. every stored event's id equals its content hash
     10. an event whose id does not match its payload is refused end-to-end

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

    global DB_PATH, LOG_PATH
    old_db_path, old_log_path = DB_PATH, LOG_PATH
    tmp = tempfile.TemporaryDirectory(prefix="drach-mesh-selftest-")
    servers: list[_ThreadingHTTPServer] = []
    try:
        tmp_path = Path(tmp.name)
        # Safety net for any stray _db() call: point module globals into the
        # sandbox, never at the real database or log.
        DB_PATH = tmp_path / "unused.db"
        LOG_PATH = tmp_path / "selftest.log"
        reset_metrics()

        mesh_id = f"selftest-{uuid.uuid4().hex[:8]}"

        def make_node(node_id: str, compress_payloads: bool) -> dict:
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
            handler = _make_mesh_handler(cfg, registry, "selftest", db_path=db_path)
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
            applied_a == 2 and applied_b == 2
            and ids_a == ids_b and len(ids_a) == 4,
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
        check(
            "replicated_turn_matches_source",
            bool(row) and tuple(row[:4]) == (100, 50, 400, 2000)
            and row[5] == SELFTEST_MODEL_KEY,
            f"B's replica of A's turn: tokens={tuple(row[:4]) if row else None}, "
            f"model_key={row[5]!r}",
        )

        # -- 5. new records propagate mid-flight --------------------------------
        seed_turn(node_a, dict(turn_a1, turn_id="turn-2",
                               recorded_at="2026-09-29T10:01:00+00:00"))
        applied = pull(node_b, node_a)
        with _db(node_b["db"]) as conn:
            linked = conn.execute(
                """SELECT t.id IS NOT NULL FROM tool_calls tc
                   LEFT JOIN turns t ON t.id = tc.turn_pk
                   WHERE tc.session_id = ? AND tc.turn_id = 'turn-2'""",
                (session_a,),
            ).fetchone()
        check(
            "new_records_propagate",
            applied >= 2 and turn_row(node_b["db"], session_a, "turn-2") is not None
            and bool(linked) and linked[0] == 1,
            f"B applied {applied} new event(s); replicated tool_call's "
            f"turn_pk resolved: {bool(linked) and linked[0] == 1}",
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

        stale = dict(turn_a1, output_tokens=11,
                     recorded_at="2026-09-29T09:00:00+00:00")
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
            and oplog_ids(node_a["db"]) == oplog_ids(node_b["db"]),
            f"second round applied {applied_a}/{applied_b} event(s); "
            "oplogs remain identical",
        )

        # -- 8. synthetic session ids never materialize ---------------------------
        synthetic = dict(turn_a1, session_id="__selftest_synthetic__")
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
        forged_canonical = _canonical(dict(turn_a1, session_id=session_c))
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
    except Exception as exc:  # unexpected failure -> report, don't raise
        check("self_test_completed", False, f"unexpected error: {exc!r}")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        DB_PATH, LOG_PATH = old_db_path, old_log_path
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
