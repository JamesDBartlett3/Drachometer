#!/usr/bin/env python3
"""Shared helpers for drachometer components (hook, mesh, installer, server).

Single source of truth for the pieces that used to be copy-pasted (and had
already drifted) across the hook, the mesh module, and the installer:

- the offline fallback model-tier pricing and the drachometer-pricing.json
  overlay kept fresh by the update-pricing workflow,
- model attribute inference (tier, display name, version, provider, prices),
- the base SQLite schema (models / turns / tool_calls / mesh oplog),
- this machine's identity, and which machine each row belongs to,
- hourly usage totals, which outlive the detail that retention purges.

Every component imports this module from the install directory (the installer
copies all files into one place), so the copies can never diverge again.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import os
import re
import socket
import sqlite3
import stat
import tempfile
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

# Prices (USD per 1M tokens) for when drachometer-pricing.json is missing or
# unreadable. That file is installed alongside this module, is updated weekly,
# and replaces these at import.
MODEL_TIER_PRICING: dict[str, dict[str, float]] = {
    "fable":  {"input": 8.0,  "output": 40.0, "cache_read": 0.8, "cache_create": 10.0},
    "opus":   {"input": 4.0,  "output": 20.0, "cache_read": 0.4, "cache_create": 5.0},
    "sonnet": {"input": 2.0,  "output": 10.0, "cache_read": 0.2, "cache_create": 2.5},
    "haiku":  {"input": 0.5,  "output": 2.5,  "cache_read": 0.05, "cache_create": 0.625},
}

PRICING_KEYS = ("input", "output", "cache_read", "cache_create")

# Bumped whenever ensure_base_schema() learns something new; the hook checks
# PRAGMA user_version first so it can skip the (much larger) DDL path on every
# invocation of a database this version of the schema has already prepared.
SCHEMA_USER_VERSION = 3

MODEL_INSERT_SQL = """
INSERT INTO models (
    model_key, model_name, model_version, model_provider,
    input_price_per_mtok, output_price_per_mtok,
    cache_read_price_per_mtok, cache_creation_price_per_mtok
) VALUES (
    :model_key, :model_name, :model_version, :model_provider,
    :input_price_per_mtok, :output_price_per_mtok,
    :cache_read_price_per_mtok, :cache_creation_price_per_mtok
)
"""

# Full base schema: the usage tables plus the mesh oplog (empty and harmless
# when mesh is disabled).
BASE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS models (
    id                           INTEGER PRIMARY KEY AUTOINCREMENT,
    model_key                    TEXT    NOT NULL UNIQUE,
    model_name                   TEXT,
    model_version                TEXT,
    model_provider               TEXT,
    input_price_per_mtok         REAL,
    output_price_per_mtok        REAL,
    cache_read_price_per_mtok    REAL,
    cache_creation_price_per_mtok REAL
);

CREATE TABLE IF NOT EXISTS turns (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id            TEXT    NOT NULL,
    turn_id               TEXT    NOT NULL,
    recorded_at           TEXT    NOT NULL,
    stop_reason           TEXT,
    input_tokens          INTEGER NOT NULL DEFAULT 0,
    output_tokens         INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
    cache_creation_tokens INTEGER NOT NULL DEFAULT 0,
    model_id              INTEGER REFERENCES models(id),
    UNIQUE(session_id, turn_id)
);

CREATE TABLE IF NOT EXISTS tool_calls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    turn_pk     INTEGER REFERENCES turns(id) ON DELETE CASCADE,
    session_id  TEXT    NOT NULL,
    turn_id     TEXT    NOT NULL,
    recorded_at TEXT    NOT NULL,
    tool_name   TEXT,
    tool_input  TEXT,
    exit_code   INTEGER,
    error       TEXT
);

CREATE INDEX IF NOT EXISTS idx_turns_session ON turns(session_id, turn_id);
CREATE INDEX IF NOT EXISTS idx_turns_recorded_at ON turns(recorded_at);
CREATE INDEX IF NOT EXISTS idx_calls_turn_pk ON tool_calls(turn_pk);
CREATE INDEX IF NOT EXISTS idx_calls_session ON tool_calls(session_id, turn_id);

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
CREATE INDEX IF NOT EXISTS idx_oplog_created_at     ON oplog(created_at);
"""

# Which machine used what. usage_hourly keeps one row per machine, UTC hour,
# model, folder and branch. The owning machine computes its rows and numbers
# every change (rev), so peers can ask for "everything after rev N"; rev 0
# marks a stand-in computed by another machine, which any real row replaces.
MACHINE_SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS mesh_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS machines (
    machine_id TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage_hourly (
    machine_id            TEXT    NOT NULL,
    hour                  TEXT    NOT NULL,
    model_key             TEXT    NOT NULL,
    cwd                   TEXT    NOT NULL,
    git_branch            TEXT    NOT NULL,
    turns                 INTEGER NOT NULL,
    session_starts        INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_creation_tokens INTEGER NOT NULL,
    tool_counts           TEXT    NOT NULL,
    rev                   INTEGER NOT NULL,
    PRIMARY KEY (machine_id, hour, model_key, cwd, git_branch)
);
CREATE INDEX IF NOT EXISTS idx_usage_hourly_rev ON usage_hourly(machine_id, rev);
"""

# Columns added after the schema above first shipped; ALTER ... ADD COLUMN is
# idempotent-by-exception because SQLite has no IF NOT EXISTS for columns.
TURNS_EXTRA_COLUMNS: list[tuple[str, str]] = [
    ("cwd", "TEXT"),
    ("git_branch", "TEXT"),
    ("model", "TEXT"),
    ("model_id", "INTEGER REFERENCES models(id)"),
    ("machine_id", "TEXT"),
    ("tool_counts", "TEXT"),  # canonical JSON: {"Bash": 3, "Read": 1}
    ("session_start", "INTEGER"),  # 1 on the first turn of its session
]


def load_pricing_overrides(path: Path | None = None) -> None:
    """Overlay MODEL_TIER_PRICING with drachometer-pricing.json.

    A tier only overrides its fallback when all four price keys are present and
    numeric; a partially-corrupt or half-updated file must not be able to price
    some dimensions and silently leave others as NULL.
    """
    pricing_path = path or Path(__file__).resolve().parent / "drachometer-pricing.json"
    try:
        data = json.loads(pricing_path.read_text(encoding="utf-8"))
        tiers = data.get("tiers", data) if isinstance(data, dict) else None
        if not isinstance(tiers, dict):
            return
        for tier, prices in tiers.items():
            if isinstance(prices, dict) and all(
                isinstance(prices.get(key), (int, float)) for key in PRICING_KEYS
            ):
                MODEL_TIER_PRICING[tier] = {key: float(prices[key]) for key in PRICING_KEYS}
    except (OSError, json.JSONDecodeError, ValueError):
        pass


load_pricing_overrides()


def infer_model_attributes(model_key: str | None) -> dict:
    """Derive display/pricing attributes for a model key (e.g. 'claude-opus-5-5')."""
    key = (model_key or "").strip()
    lower = key.lower()
    if not key:
        return {
            "model_name": None,
            "model_version": None,
            "model_provider": None,
            "input_price_per_mtok": None,
            "output_price_per_mtok": None,
            "cache_read_price_per_mtok": None,
            "cache_creation_price_per_mtok": None,
        }

    if "fable" in lower:
        tier = "fable"
    elif "opus" in lower:
        tier = "opus"
    elif "sonnet" in lower:
        tier = "sonnet"
    elif "haiku" in lower:
        tier = "haiku"
    else:
        tier = None

    parts = [p for p in key.split("-") if p]
    model_name = (
        " ".join(parts[:2]).title()
        if len(parts) >= 2 and parts[0].lower() == "claude"
        else (parts[0].title() if parts else None)
    )
    version_match = re.search(r"(\d+(?:[-.]\d+)*(?:-\d{8})?)", key)
    pricing = MODEL_TIER_PRICING.get(tier or "", {})
    return {
        "model_name": model_name,
        "model_version": version_match.group(1) if version_match else None,
        "model_provider": "Anthropic" if lower.startswith("claude") else None,
        "input_price_per_mtok": pricing.get("input"),
        "output_price_per_mtok": pricing.get("output"),
        "cache_read_price_per_mtok": pricing.get("cache_read"),
        "cache_creation_price_per_mtok": pricing.get("cache_create"),
    }


def insert_model_row(conn: sqlite3.Connection, model_key: str, attrs: dict) -> int:
    cur = conn.execute(MODEL_INSERT_SQL, {"model_key": model_key, **attrs})
    return cur.lastrowid


def ensure_model_row(conn: sqlite3.Connection, model_key: str | None) -> int | None:
    """Return the models.id for ``model_key``, creating a priced row if needed."""
    key = (model_key or "").strip()
    if not key:
        return None
    row = conn.execute("SELECT id FROM models WHERE model_key = ?", (key,)).fetchone()
    if row:
        return row[0]
    return insert_model_row(conn, key, infer_model_attributes(key))


def ensure_machine_schema(conn: sqlite3.Connection) -> None:
    """Add the per-machine tables and any missing ``turns`` columns."""
    conn.executescript(MACHINE_SCHEMA_DDL)
    for col, typedef in TURNS_EXTRA_COLUMNS:
        try:
            conn.execute(f"ALTER TABLE turns ADD COLUMN {col} {typedef}")
        except sqlite3.OperationalError:
            pass
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_turns_machine ON turns(machine_id, recorded_at)")
    except sqlite3.OperationalError:
        pass  # no turns table yet


def ensure_base_schema(conn: sqlite3.Connection, backfill_model_ids: bool = True) -> None:
    """Create/upgrade the base schema and stamp PRAGMA user_version.

    Idempotent and safe to run on an empty database, a legacy pre-mesh
    database, or a fully current one. Pass ``backfill_model_ids=False`` to
    skip linking legacy inline model names (the installer does that itself so
    it can prompt the user for prices of unknown models).
    """
    conn.executescript(BASE_SCHEMA_DDL)
    ensure_machine_schema(conn)
    try:
        conn.execute("ALTER TABLE tool_calls ADD COLUMN uid TEXT")
    except sqlite3.OperationalError:
        pass
    conn.execute("CREATE INDEX IF NOT EXISTS idx_turns_model_id ON turns(model_id)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_tool_calls_uid ON tool_calls(uid)")
    # Legacy databases logged model names inline on turns; give them the model
    # dimension so per-model pricing works everywhere.
    if backfill_model_ids:
        rows = conn.execute(
            "SELECT id, model FROM turns WHERE model_id IS NULL AND model IS NOT NULL AND TRIM(model) <> ''"
        ).fetchall()
        for turn_pk, model_key in rows:
            model_id = ensure_model_row(conn, model_key)
            if model_id is not None:
                conn.execute("UPDATE turns SET model_id = ? WHERE id = ?", (model_id, turn_pk))
    conn.execute(f"PRAGMA user_version = {SCHEMA_USER_VERSION}")
    conn.commit()


def is_synthetic_session(session_id: str | None) -> bool:
    """True for reserved ``__dunder__`` session ids (installer smoke tests and
    the like), which never count as usage."""
    return bool(session_id) and session_id.startswith("__") and session_id.endswith("__")


# --------------------------------------------------------------------------- #
# Machine identity
# --------------------------------------------------------------------------- #
def _read_app_version() -> str:
    data = _read_json_object(Path(__file__).resolve().parent / "drachometer-version.json")
    return str(data.get("version") or "")


MACHINE_PATH = Path.home() / ".claude" / "drachometer-machine.json"
MESH_CONFIG_PATH = Path.home() / ".claude" / "drachometer-mesh.json"
LOCAL_MACHINE_KEY = "local_machine_id"  # in mesh_meta, for the dashboard
# In mesh_meta: detail recorded before this was purged by the retention window.
PURGED_BEFORE_KEY = "compaction_watermark"


def _read_json_object(path: Path) -> dict:
    try:
        # utf-8-sig: Windows PowerShell 5 saves UTF-8 files with a BOM.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# Read once: a long-running server must report the version of the code it runs,
# not of files an update has since put on disk.
APP_VERSION = _read_app_version()


def _os_fingerprint() -> str | None:
    """Hash of the operating system's own installation id, or None.

    Only used to notice that ~/.claude was copied to another computer. It is
    not the machine id: CPU serials are often blank or shared by a whole model
    line, and cloned VMs share this one too.
    """
    try:
        if os.name == "nt":
            import winreg
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
            ) as key:
                raw = str(winreg.QueryValueEx(key, "MachineGuid")[0])
        else:
            raw = Path("/etc/machine-id").read_text(encoding="utf-8").strip()
    except (OSError, ImportError):
        return None
    return hashlib.sha256(f"drachometer:{raw}".encode("utf-8")).hexdigest()[:32] if raw else None


def _create_exclusively(path: Path, payload: dict) -> bool:
    """Create ``path`` in one step, or return False if it already exists.
    Several hooks can start at once and must agree on a single id."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, indent=2) + "\n")
        if os.name == "nt":
            os.rename(tmp_name, path)  # refuses to replace an existing file
        else:
            os.link(tmp_name, path)
        return True
    except FileExistsError:
        return False
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def new_machine_identity(machine_id: str | None = None) -> dict:
    return {
        "machine_id": machine_id or uuid.uuid4().hex,
        "name": socket.gethostname() or "unnamed machine",
        "fingerprint": _os_fingerprint(),
    }


def machine_identity() -> dict:
    """This machine's ``{"machine_id", "name", ...}``, created on first use.

    An existing mesh node keeps its node id. If ~/.claude was copied here from
    another computer, this one gets an id of its own so the two do not mix.
    """
    stored = _read_json_object(MACHINE_PATH)
    if not (isinstance(stored.get("machine_id"), str) and stored["machine_id"]):
        node_id = _read_json_object(MESH_CONFIG_PATH).get("node_id")
        created = new_machine_identity(node_id if isinstance(node_id, str) else None)
        if _create_exclusively(MACHINE_PATH, created):
            return created
        stored = _read_json_object(MACHINE_PATH)  # another process was faster
        if not (isinstance(stored.get("machine_id"), str) and stored["machine_id"]):
            write_json_atomic(MACHINE_PATH, created)  # the file is damaged
            return created
    current = new_machine_identity(stored["machine_id"])
    known, now = stored.get("fingerprint"), current["fingerprint"]
    if known and now and known != now:
        # Derived, not random: hooks running at the same time must agree.
        copied = f"{stored['machine_id']}:{now}".encode("utf-8")
        current["machine_id"] = hashlib.sha256(copied).hexdigest()[:32]
    elif now is None:
        current["fingerprint"] = known
    if current != stored:
        write_json_atomic(MACHINE_PATH, current)
    return current


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM mesh_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO mesh_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def record_machine_name(conn: sqlite3.Connection, machine_id: str, name: str,
                        updated_at: str | None = None) -> None:
    """Remember a machine's display name; the most recent one wins."""
    updated_at = updated_at or datetime.now(timezone.utc).isoformat()
    held = conn.execute(
        "SELECT name, updated_at FROM machines WHERE machine_id = ?", (machine_id,)).fetchone()
    if held and held[1] >= updated_at:
        return
    conn.execute("INSERT OR REPLACE INTO machines(machine_id, name, updated_at) VALUES (?, ?, ?)",
                 (machine_id, name, updated_at))


def register_local_machine(conn: sqlite3.Connection, identity: dict) -> None:
    """Tell the database which machine it lives on. The first call also gives
    rows from before machine ids existed an owner. Cheap when nothing changed."""
    machine_id, name = identity["machine_id"], identity.get("name") or "unnamed machine"
    known = conn.execute("SELECT name FROM machines WHERE machine_id = ?", (machine_id,)).fetchone()
    if get_meta(conn, LOCAL_MACHINE_KEY) == machine_id and known and known[0] == name:
        return
    record_machine_name(conn, machine_id, name)
    assign_machine_ids(conn, machine_id)
    refresh_hourly_totals(conn, machine_id)
    set_meta(conn, LOCAL_MACHINE_KEY, machine_id)
    conn.commit()


def prepare_database(conn: sqlite3.Connection) -> dict:
    """Upgrade the schema if needed and register this machine; returns its
    identity. Every process that writes usage calls this first."""
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_USER_VERSION:
        ensure_base_schema(conn)
    identity = machine_identity()
    register_local_machine(conn, identity)
    return identity


# --------------------------------------------------------------------------- #
# Row ownership and per-turn tool counts
# --------------------------------------------------------------------------- #
def assign_machine_ids(conn: sqlite3.Connection, default_machine: str) -> None:
    """Fill in ``machine_id``, ``session_start`` and ``tool_counts`` on turns
    that lack them.

    The owner comes from the turn's replication event, else from another turn
    of the same session (a session runs on one machine), else the default.
    """
    missing = conn.execute(
        "SELECT id, session_id, turn_id FROM turns WHERE machine_id IS NULL").fetchall()
    if missing:
        _link_tool_calls(conn)
        by_turn: dict[tuple, str] = {}
        by_session: dict[str, str] = {}
        for origin, payload in conn.execute(
            "SELECT origin_node, payload FROM oplog WHERE entity = 'turn'"
        ):
            try:
                event = json.loads(payload)
                session_id, turn_id = event["session_id"], event["turn_id"]
            except (ValueError, KeyError, TypeError):
                continue
            by_turn[(session_id, turn_id)] = origin
            by_session[session_id] = origin
        conn.executemany(
            "UPDATE turns SET machine_id = ? WHERE id = ?",
            [(by_turn.get((session_id, turn_id)) or by_session.get(session_id) or default_machine,
              turn_pk) for turn_pk, session_id, turn_id in missing],
        )
    conn.execute(
        """UPDATE turns SET session_start = NOT EXISTS (
               SELECT 1 FROM turns e WHERE e.session_id = turns.session_id
               AND (e.recorded_at, e.id) < (turns.recorded_at, turns.id))
           WHERE session_start IS NULL""")
    counts: dict[int, Counter] = {}
    for turn_pk, tool_name, count in conn.execute(
        """SELECT tc.turn_pk, tc.tool_name, COUNT(*)
           FROM tool_calls tc JOIN turns t ON t.id = tc.turn_pk
           WHERE t.tool_counts IS NULL AND tc.tool_name IS NOT NULL
           GROUP BY tc.turn_pk, tc.tool_name"""
    ):
        counts.setdefault(turn_pk, Counter())[tool_name] = count
    conn.executemany("UPDATE turns SET tool_counts = ? WHERE id = ?",
                     [(encode_tool_counts(c), turn_pk) for turn_pk, c in counts.items()])


def _link_tool_calls(conn: sqlite3.Connection) -> None:
    """Attach every tool call to the turn it ran in: the first one recorded at
    or after it in its session.

    The numbers in ``turn_id`` can't tell. They grow with every tool result, so
    a turn's calls carry lower numbers than the turn itself, and releases up to
    0.0.5 attached most calls to the turn before. Calls after a session's last
    turn stay unattached: that turn may still be running.
    """
    conn.execute(
        """UPDATE tool_calls SET turn_pk = (
               SELECT t.id FROM turns t
               WHERE t.session_id = tool_calls.session_id
                 AND t.recorded_at >= tool_calls.recorded_at
                 AND instr(t.turn_id, '#') = 0
               ORDER BY t.recorded_at, t.id LIMIT 1)"""
    )


def encode_tool_counts(counts: dict) -> str:
    return json.dumps(counts, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def decode_tool_counts(text: object) -> dict[str, int]:
    try:
        data = json.loads(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if type(v) is int and v > 0}


def update_tool_counts(conn: sqlite3.Connection, turn_pk: int) -> str:
    counts = dict(conn.execute(
        "SELECT tool_name, COUNT(*) FROM tool_calls "
        "WHERE turn_pk = ? AND tool_name IS NOT NULL GROUP BY tool_name", (turn_pk,)))
    encoded = encode_tool_counts(counts)
    conn.execute("UPDATE turns SET tool_counts = ? WHERE id = ?", (encoded, turn_pk))
    return encoded


# --------------------------------------------------------------------------- #
# Hourly totals
# --------------------------------------------------------------------------- #
_TOTAL_VALUES = ("turns", "session_starts", "input_tokens", "output_tokens",
                 "cache_read_tokens", "cache_creation_tokens", "tool_counts")
_EMPTY_TOTALS = (0, 0, 0, 0, 0, 0, "{}")
TOTALS_COLUMNS = ("machine_id", "hour", "model_key", "cwd", "git_branch", *_TOTAL_VALUES, "rev")


def hour_of(recorded_at: str) -> str:
    return recorded_at[:13]  # "2026-12-24T21"; timestamps are ISO-8601 UTC


def store_totals_row(conn: sqlite3.Connection, row: tuple) -> bool:
    """Insert one usage_hourly row unless a same-or-newer revision is held."""
    marks = ", ".join("?" * len(TOTALS_COLUMNS))
    updates = ", ".join(f"{c} = excluded.{c}" for c in (*_TOTAL_VALUES, "rev"))
    cur = conn.execute(
        f"INSERT INTO usage_hourly ({', '.join(TOTALS_COLUMNS)}) VALUES ({marks}) "
        "ON CONFLICT(machine_id, hour, model_key, cwd, git_branch) DO UPDATE SET "
        f"{updates} WHERE excluded.rev > usage_hourly.rev", row)
    return cur.rowcount > 0


def refresh_hourly_totals(conn: sqlite3.Connection, machine_id: str,
                          hours: set[str] | None = None, stand_in: bool = False) -> int:
    """Recompute ``machine_id``'s totals from its turns; returns rows changed.

    An hour that has fewer turns than its stored total, or as many turns and
    fewer tokens, was purged (or its turns have not arrived yet), so the total is
    kept; a turn that moves to another hour is taken out first, by uncount_turn.
    ``stand_in`` is for another machine's turns: it only fills hours that have no
    total at all.
    """
    where, params = "t.machine_id = ?", [machine_id]
    if hours is not None:
        # ":" .. ";" is exactly the range of timestamps starting with the hour.
        where += " AND (" + (" OR ".join(
            ["(t.recorded_at >= ? AND t.recorded_at < ?)"] * len(hours)) or "0") + ")"
        params += [bound for hour in sorted(hours) for bound in (hour + ":", hour + ";")]
    rows = conn.execute(
        f"""SELECT t.recorded_at, COALESCE(m.model_key, t.model, ''), COALESCE(t.cwd, ''),
                   COALESCE(t.git_branch, ''), t.session_id, t.tool_counts,
                   instr(t.turn_id, '#') = 0, t.session_start, t.input_tokens, t.output_tokens,
                   t.cache_read_tokens, t.cache_creation_tokens
            FROM turns t LEFT JOIN models m ON m.id = t.model_id WHERE {where}""", params)
    live: dict[str, dict[tuple, list]] = {}
    for recorded_at, model, cwd, branch, session_id, tools, *counts in rows:
        if is_synthetic_session(session_id):
            continue
        total = live.setdefault(hour_of(recorded_at), {}).setdefault(
            (model, cwd, branch), [0, 0, 0, 0, 0, 0, Counter()])
        for i, value in enumerate(counts):
            total[i] += value or 0
        total[6].update(decode_tool_counts(tools))

    stored: dict[str, dict[tuple, tuple]] = {}
    in_hours = "" if hours is None else f" AND hour IN ({', '.join('?' * len(hours))})"
    for hour, model, cwd, branch, *values in conn.execute(
        f"SELECT hour, model_key, cwd, git_branch, {', '.join(_TOTAL_VALUES)} "
        f"FROM usage_hourly WHERE machine_id = ?{in_hours}", (machine_id, *sorted(hours or ()))
    ):
        stored.setdefault(hour, {})[(model, cwd, branch)] = tuple(values)

    next_rev = 0 if stand_in else 1 + (conn.execute(
        "SELECT MAX(rev) FROM usage_hourly WHERE machine_id = ?", (machine_id,)).fetchone()[0] or 0)
    def size(totals: dict) -> tuple[int, int]:
        return (sum(t[0] for t in totals.values()), sum(sum(t[2:6]) for t in totals.values()))

    changed = 0
    for hour in sorted(live if hours is None else hours):
        new, old = live.get(hour, {}), stored.get(hour, {})
        fewer = size(new) < size(old)
        if (stand_in and old) or fewer:
            continue
        for key in sorted(new.keys() | old.keys()):
            total = new.get(key)
            values = (*total[:6], encode_tool_counts(total[6])) if total else _EMPTY_TOTALS
            if values != old.get(key):
                store_totals_row(conn, (machine_id, hour, *key, *values, next_rev))
                next_rev += 0 if stand_in else 1
                changed += 1
    return changed


def uncount_turn(conn: sqlite3.Connection, machine_id: str, session_id: str,
                 turn_id: str) -> None:
    """Take a turn that is about to move to another hour out of its hour's
    totals. Subtracted rather than recounted from the turns there, because a
    total may cover turns that are not in this database."""
    if is_synthetic_session(session_id):
        return  # never counted
    rev = 1 + (conn.execute(
        "SELECT MAX(rev) FROM usage_hourly WHERE machine_id = ?", (machine_id,)).fetchone()[0] or 0)
    rows = conn.execute(
        """SELECT t.recorded_at, COALESCE(m.model_key, t.model, ''), COALESCE(t.cwd, ''),
                  COALESCE(t.git_branch, ''), t.tool_counts, instr(t.turn_id, '#') = 0,
                  t.session_start, t.input_tokens, t.output_tokens, t.cache_read_tokens,
                  t.cache_creation_tokens
           FROM turns t LEFT JOIN models m ON m.id = t.model_id
           WHERE t.session_id = ?1
             AND (t.turn_id = ?2 OR substr(t.turn_id, 1, length(?2) + 1) = ?2 || '#')""",
        (session_id, turn_id)).fetchall()
    for recorded_at, model, cwd, branch, tools, *counts in rows:
        key = (machine_id, hour_of(recorded_at), model, cwd, branch)
        held = conn.execute(
            f"SELECT {', '.join(_TOTAL_VALUES)} FROM usage_hourly WHERE machine_id = ?"
            " AND hour = ? AND model_key = ? AND cwd = ? AND git_branch = ?", key).fetchone()
        if held:
            left = [max(0, have - (gone or 0)) for have, gone in zip(held, counts)]
            used = Counter(decode_tool_counts(held[-1])) - Counter(decode_tool_counts(tools))
            store_totals_row(conn, (*key, *left, encode_tool_counts(used), rev))
            rev += 1


def merge_own_totals(conn: sqlite3.Connection, machine_id: str, rows: list[tuple],
                     from_peer: bool) -> None:
    """Merge another copy of this machine's own totals into this database.

    Needed after the database was reset (peers then hold newer totals than we
    do) and when an old copy is imported. For each key the row covering more
    turns, then more tokens, wins. Every row that peers may not have yet gets a new revision, or
    they would never ask for it.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    held = {row[1:5]: row for row in conn.execute(
        f"SELECT {', '.join(TOTALS_COLUMNS)} FROM usage_hourly WHERE machine_id = ?", (machine_id,))}
    theirs = {row[1:5]: row for row in rows}
    known_to_peers = theirs if from_peer else held
    next_rev = 1 + max((row[-1] for row in (*held.values(), *rows)), default=0)
    conn.execute("DELETE FROM usage_hourly WHERE machine_id = ?", (machine_id,))
    for key in sorted(held.keys() | theirs.keys()):
        best = max((r[key] for r in (theirs, held) if key in r), key=lambda row: (row[5], sum(row[7:11])))
        known = known_to_peers.get(key)
        if known and known[:-1] == best[:-1]:
            store_totals_row(conn, known)
        else:
            store_totals_row(conn, (*best[:-1], next_rev))
            next_rev += 1


def save_totals_before_purge(conn: sqlite3.Connection, cutoff: str) -> None:
    """Make sure every turn recorded before ``cutoff`` is counted in a total."""
    local = get_meta(conn, LOCAL_MACHINE_KEY)
    hours: dict[str, set[str]] = {}
    for machine_id, hour in conn.execute(
        "SELECT DISTINCT COALESCE(machine_id, ?), substr(recorded_at, 1, 13) "
        "FROM turns WHERE recorded_at < ?", (local, cutoff)
    ):
        if machine_id:
            hours.setdefault(machine_id, set()).add(hour)
    for machine_id, machine_hours in hours.items():
        _refresh_hours(conn, machine_id, machine_hours, stand_in=machine_id != local)


def _refresh_hours(conn: sqlite3.Connection, machine_id: str, hours: set[str],
                   stand_in: bool = False) -> None:
    ordered = sorted(hours)
    for i in range(0, len(ordered), 200):  # stay below SQLite's variable limit
        refresh_hourly_totals(conn, machine_id, set(ordered[i:i + 200]), stand_in=stand_in)


# --------------------------------------------------------------------------- #
# Transcripts: what each turn really used
#
# Every API call, a subagent's included, is in a transcript with an id and a
# time. A call belongs to the first turn of its session recorded at or after it,
# the same rule as for tool calls. Applying it again finds what was missing the
# first time, so the hook, the dashboard server, and the repair of turns
# recorded by releases up to 0.0.5 (which counted only a turn's last call) all
# share the code below.
#
# A turn has one row for its main model. Usage by other models, typically
# subagents, goes into rows named "<turn_id>#<model>", so each is priced
# correctly. Those rows carry tokens but do not count as turns.
# --------------------------------------------------------------------------- #
PROJECTS_DIR = Path.home() / ".claude" / "projects"
TRANSCRIPTS_READ_KEY = "transcripts_read_at"  # in mesh_meta
FINAL_MESSAGE_WAIT = 1.0  # seconds; it is often written just after Stop fires
INTERRUPTED_AFTER = 3600  # seconds without activity before a turn counts as abandoned
_USAGE_KEYS = ("input_tokens", "output_tokens",
               "cache_read_input_tokens", "cache_creation_input_tokens")


class ApiCall(NamedTuple):
    message_id: str
    at: str
    model: str
    tokens: tuple[int, ...]
    stop_reason: str | None
    subagent: bool


class Transcript(NamedTuple):
    calls: list[ApiCall]
    user_lines: int  # prompts and tool results; the N in "turn-N"
    finished: bool  # the latest reply is complete
    prompts: list[str]  # when the session was told something new; tool results aren't


def _transcript_files(path: Path) -> list[Path]:
    return [path, *sorted((path.with_suffix("") / "subagents").rglob("*.jsonl"))]


def _says_something(entry: dict) -> bool:
    """Whether a user line asks for something, rather than handing back a tool
    result or noting that the reply was stopped."""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    return any(isinstance(block, dict) and block.get("type") != "tool_result"
               and not str(block.get("text", "")).startswith("[Request interrupted")
               for block in content or [])


def _read_transcript_file(path: Path, subagent: bool, calls: dict[str, ApiCall],
                          until: str, prompts: list[str]) -> tuple[int, bool]:
    user_lines, finished = 0, False
    with path.open("rb") as fh:
        for number, line in enumerate(fh):
            if b'"usage"' not in line and b'"user"' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # still being written
            if not isinstance(entry, dict):
                continue
            at = str(entry.get("timestamp") or "").replace("Z", "+00:00")
            if entry.get("type") == "user":
                if not subagent and at > until:
                    break  # queued for the next turn
                user_lines += 1
                finished = False
                if not (subagent or entry.get("isSidechain") or entry.get("isMeta")
                        or entry.get("isCompactSummary")) and _says_something(entry):
                    prompts.append(at)
                continue
            message = entry.get("message")
            if not isinstance(message, dict) or not message.get("model"):
                continue
            aside = subagent or bool(entry.get("isSidechain"))
            stop_reason = message.get("stop_reason")
            if not aside:
                finished = stop_reason not in (None, "tool_use")
            usage, model = message.get("usage"), str(message["model"])
            if not isinstance(usage, dict) or model.startswith("<"):
                continue  # "<synthetic>" marks an error message, not an API call
            values = (usage.get(key) for key in _USAGE_KEYS)
            # A call spans several lines that repeat its id and usage.
            message_id = str(message.get("id") or f"{path.stem}:{number}")
            calls[message_id] = ApiCall(
                message_id, at, model, tuple(v if isinstance(v, int) else 0 for v in values),
                stop_reason, aside)
    return user_lines, finished


def read_transcript(path: Path, until: str = "9999", strict: bool = False) -> Transcript:
    """Every API call of a session, oldest first, including its subagents'. A
    subagent transcript that cannot be read is skipped unless ``strict``."""
    calls: dict[str, ApiCall] = {}
    prompts: list[str] = []
    main, *subagents = _transcript_files(path)
    for file in subagents:
        try:
            _read_transcript_file(file, True, calls, until, prompts)
        except OSError:
            if strict:
                raise
    user_lines, finished = _read_transcript_file(main, False, calls, until, prompts)
    return Transcript(sorted(calls.values(), key=lambda call: call.at), user_lines, finished,
                      prompts)


def read_finished_transcript(path: Path, until: str | None = None) -> Transcript:
    """Like read_transcript, but gives the turn's final message a moment to arrive."""
    until = until or datetime.now(timezone.utc).isoformat()
    deadline = time.monotonic() + FINAL_MESSAGE_WAIT
    size, transcript = -1, Transcript([], 0, False, [])
    while True:
        current = path.stat().st_size
        if current != size:
            size = current
            transcript = read_transcript(path, until)
        if transcript.finished or time.monotonic() >= deadline:
            return transcript
        time.sleep(0.05)


@lru_cache(maxsize=512)
def _message_ids(path: Path, mtime_ns: int) -> frozenset[str]:
    return frozenset(call.message_id for call in read_transcript(path).calls)


def own_calls(conn: sqlite3.Connection, session_id: str, path: Path,
              calls: list[ApiCall]) -> list[ApiCall]:
    """``calls`` without those copied from an earlier session.

    Forking a session copies its history, message ids included, into the new
    transcript. Those calls were already counted where they were made.
    """
    if not calls:
        return calls
    first_turn = "SELECT MIN(recorded_at) FROM turns WHERE session_id = ?"
    ours = conn.execute(first_turn, (session_id,)).fetchone()[0] or "9999"
    try:
        began = datetime.fromisoformat(calls[0].at).timestamp()
    except ValueError:
        began = 0.0
    copied: set[str] = set()
    for other in path.parent.glob("*.jsonl"):
        try:
            stat_result = other.stat()
            if other == path or stat_result.st_mtime < began:
                continue
            theirs = conn.execute(first_turn, (other.stem,)).fetchone()[0]
            if theirs and theirs < ours:
                copied |= _message_ids(other, stat_result.st_mtime_ns)
        except OSError:
            continue
    return [call for call in calls if call.message_id not in copied]


def waiting_turn(conn: sqlite3.Connection, session_id: str, calls: list[ApiCall],
                 prompts: list[str]) -> tuple[str, str, str | None] | None:
    """(turn_id, recorded_at, stop_reason) of the session's last turn, if it was
    once written off as interrupted and nothing new has been said since: it was
    only waiting, on a permission prompt for example, and is still the current
    turn. That includes a repeat of the Stop that completed it, which has no call
    of its own to add."""
    row = conn.execute(
        "SELECT turn_id, recorded_at, stop_reason FROM turns WHERE session_id = ?"
        " AND instr(turn_id, '#') = 0 ORDER BY recorded_at DESC, id DESC LIMIT 1",
        (session_id,)).fetchone()
    if not row or not row[0].startswith("interrupted-") or any(at > row[1] for at in prompts):
        return None
    # A queued prompt can be stamped before the reply it waited behind.
    if row[2] != "interrupted" and any(c.at > row[1] and not c.subagent for c in calls):
        return None
    return tuple(row)


def update_session_usage(conn: sqlite3.Connection, machine_id: str, session_id: str,
                         calls: list[ApiCall], latest_only: bool = False,
                         record_interrupted: bool = False,
                         origin: tuple = (None, None),
                         prompts: list[str] | None = None) -> list[int]:
    """Set the usage of this machine's turns in a session from its API calls;
    returns the ids of the rows that changed. Does not commit.

    Usage only ever grows: a transcript that was trimmed, or whose older turns
    were purged here, must not lower what was recorded. ``latest_only`` stops at
    the last two turns, the only ones that can still change while a session
    runs. ``record_interrupted`` gives calls after the last turn a turn of their
    own once they are old enough that no Stop will follow. ``origin`` is the
    (cwd, branch) for such a turn in a session that has no turn yet. With
    ``prompts``, a turn recorded that way and then resumed is carried on instead.
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    turns, extras = [], {}
    for row in conn.execute(
        """SELECT t.id, t.turn_id, t.recorded_at, t.machine_id, COALESCE(m.model_key, t.model),
                  t.cwd, t.git_branch, t.input_tokens, t.output_tokens,
                  t.cache_read_tokens, t.cache_creation_tokens
           FROM turns t LEFT JOIN models m ON m.id = t.model_id
           WHERE t.session_id = ? ORDER BY t.recorded_at, t.id""", (session_id,)
    ):
        if "#" in row[1]:
            extras.setdefault(row[1].split("#", 1)[0], []).append(row)
        else:
            turns.append(row)
    if not turns and not record_interrupted:
        return []

    purged_before = get_meta(conn, PURGED_BEFORE_KEY) or ""
    def timestamp(at: str) -> float:
        try:
            return datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError, OverflowError):
            return 0.0

    cutoff = timestamp(purged_before + "00+00:00" if purged_before.endswith(":")
                       else purged_before) if purged_before else None
    turns.sort(key=lambda row: timestamp(row[2]))
    times = [timestamp(row[2]) for row in turns]
    by_turn: dict[int, list[ApiCall]] = {}
    for call in calls:
        at = timestamp(call.at)
        if cutoff is None or at >= cutoff:  # older ones are in the hourly totals
            by_turn.setdefault(bisect.bisect_left(times, at), []).append(call)

    changed: dict[int, str] = {}  # turns.id -> recorded_at
    unclaimed = by_turn.pop(len(turns), [])
    abandoned = datetime.fromtimestamp(time.time() - INTERRUPTED_AFTER, timezone.utc).isoformat()
    # What the new turn takes from the one before it; a first turn has none.
    previous = turns[-1] if turns else (None, None, None, machine_id, None, *origin)
    left = set()  # the hour a carried-on turn moved out of
    if record_interrupted and unclaimed and unclaimed[-1].at < abandoned \
            and previous[3] == machine_id:
        waiting = None if prompts is None else waiting_turn(conn, session_id, calls, prompts)
        if waiting and waiting[2] == "interrupted":  # a completed one is left as it is
            left = {hour_of(waiting[1])}
            by_turn.setdefault(len(turns) - 1, []).extend(unclaimed)
            turns[-1] = _extend_interrupted_turn(conn, session_id, previous, unclaimed)
        else:
            by_turn[len(turns)] = unclaimed
            turns.append(_insert_interrupted_turn(conn, session_id, previous, unclaimed))
        changed[turns[-1][0]] = turns[-1][2]

    for index in range(max(0, len(turns) - 2) if latest_only else 0, len(turns)):
        turn_pk, turn_id, recorded_at, owner, model, cwd, branch, *stored = turns[index]
        used = by_turn.get(index)
        if not used or owner != machine_id:
            continue
        others = extras.get(turn_id, [])
        by_model: dict[str, list[int]] = {}
        for call in used:
            total = by_model.setdefault(call.model, [0, 0, 0, 0])
            for i, value in enumerate(call.tokens):
                total[i] += value
        grew = sum(map(sum, by_model.values())) > sum(stored) + sum(sum(o[7:]) for o in others)
        if not grew and all(other[2] == recorded_at for other in others):
            continue
        main_calls = [call for call in used if not call.subagent]
        if not (model and (model in by_model and sum(stored) or not main_calls)):
            model = (main_calls or used)[-1].model
        conn.execute(
            """UPDATE turns SET input_tokens = ?, output_tokens = ?, cache_read_tokens = ?,
                      cache_creation_tokens = ?, model_id = ?, stop_reason = COALESCE(stop_reason, ?)
               WHERE id = ?""",
            (*by_model.pop(model, (0, 0, 0, 0)), ensure_model_row(conn, model),
             main_calls[-1].stop_reason if main_calls else None, turn_pk))
        changed[turn_pk] = recorded_at
        for other_model, tokens in by_model.items():
            row = (session_id, f"{turn_id}#{other_model}", recorded_at, *tokens, cwd, branch,
                   ensure_model_row(conn, other_model), machine_id)
            conn.execute(
                """INSERT INTO turns (session_id, turn_id, recorded_at, input_tokens, output_tokens,
                       cache_read_tokens, cache_creation_tokens, cwd, git_branch, model_id,
                       machine_id, tool_counts, session_start)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '{}', 0)
                   ON CONFLICT(session_id, turn_id) DO UPDATE SET
                       recorded_at           = excluded.recorded_at,
                       input_tokens          = excluded.input_tokens,
                       output_tokens         = excluded.output_tokens,
                       cache_read_tokens     = excluded.cache_read_tokens,
                       cache_creation_tokens = excluded.cache_creation_tokens""", row)
            changed[conn.execute("SELECT id FROM turns WHERE session_id = ? AND turn_id = ?",
                                 row[:2]).fetchone()[0]] = recorded_at
    _refresh_hours(conn, machine_id, left | {hour_of(at) for at in changed.values()})
    return list(changed)


def _insert_interrupted_turn(conn: sqlite3.Connection, session_id: str, previous: tuple,
                             calls: list[ApiCall]) -> tuple:
    """Record a turn that never got a Stop, with the tool calls it made."""
    row = (f"interrupted-{calls[0].message_id}", _last_activity(conn, session_id, calls),
           previous[3])
    cwd, branch = previous[5:7]
    turn_pk = conn.execute(
        """INSERT INTO turns (session_id, turn_id, recorded_at, machine_id, cwd, git_branch,
               stop_reason, session_start)
           VALUES (?, ?, ?, ?, ?, ?, 'interrupted',
                   NOT EXISTS (SELECT 1 FROM turns WHERE session_id = ?))""",
        (session_id, *row, cwd, branch, session_id)).lastrowid
    _attach_tool_calls(conn, session_id, turn_pk)
    return (turn_pk, *row, None, cwd, branch, 0, 0, 0, 0)


def _extend_interrupted_turn(conn: sqlite3.Connection, session_id: str, turn: tuple,
                             calls: list[ApiCall]) -> tuple:
    """Move an interrupted turn on to cover what it did after being recorded."""
    at = _last_activity(conn, session_id, calls)
    if hour_of(at) != hour_of(turn[2]):
        uncount_turn(conn, turn[3], session_id, turn[1])
    conn.execute("UPDATE turns SET recorded_at = ? WHERE id = ?", (at, turn[0]))
    _attach_tool_calls(conn, session_id, turn[0])
    return (*turn[:2], at, *turn[3:])


def _last_activity(conn: sqlite3.Connection, session_id: str, calls: list[ApiCall]) -> str:
    last_tool = conn.execute(
        "SELECT MAX(recorded_at) FROM tool_calls WHERE session_id = ? AND turn_pk IS NULL",
        (session_id,)).fetchone()[0]
    return max(calls[-1].at, last_tool or "")


def _attach_tool_calls(conn: sqlite3.Connection, session_id: str, turn_pk: int) -> None:
    conn.execute("UPDATE tool_calls SET turn_pk = ? WHERE session_id = ? AND turn_pk IS NULL",
                 (turn_pk, session_id))
    update_tool_counts(conn, turn_pk)


def _transcript_origin(path: Path) -> tuple[str | None, str | None]:
    """The (cwd, git branch) a transcript was written in."""
    with path.open("rb") as fh:
        for line in fh:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if isinstance(entry, dict) and entry.get("cwd"):
                return str(entry["cwd"]), str(entry.get("gitBranch") or "") or None
    return None, None


def catch_up_with_transcripts(conn: sqlite3.Connection, machine_id: str, checked: dict,
                              on_change=None, only: set | None = None) -> int:
    """Complete the usage of recorded sessions from their transcripts; returns
    the number of rows changed.

    Covers what the hook could not see: a message written after it ran, a turn
    that was interrupted for good, and turns recorded by older releases. Only
    transcripts changed since the last pass are read. ``checked`` remembers
    them between passes; ``on_change(conn, turn_ids)`` runs before each commit.
    ``only`` limits the pass to those sessions, and then a failure is raised
    instead of skipped: the caller is about to delete their turns.
    """
    now = time.time()
    last = float(get_meta(conn, TRANSCRIPTS_READ_KEY) or 0)
    sessions = {row[0] for row in conn.execute(
        "SELECT DISTINCT session_id FROM turns WHERE machine_id = ?", (machine_id,))}
    # Sessions interrupted before their first Stop have tool calls but no turn.
    unstopped = {row[0] for row in conn.execute(
        "SELECT DISTINCT session_id FROM tool_calls WHERE turn_pk IS NULL"
        " AND session_id NOT IN (SELECT session_id FROM turns)")}
    total, complete = 0, True
    for path in PROJECTS_DIR.glob("*/*.jsonl"):
        if (path.stem not in sessions and path.stem not in unstopped) \
                or (only is not None and path.stem not in only):
            continue
        try:
            stats = [file.stat() for file in _transcript_files(path)]
            modified = max(s.st_mtime for s in stats)
            idle = now - modified > INTERRUPTED_AFTER
            state = (sum(s.st_size for s in stats), idle)
            if modified < last - 2 * INTERRUPTED_AFTER or checked.get(path) == state:
                continue
            # The first full pass says old turns are complete, so it may not skip
            # anything either.
            transcript = read_transcript(path, strict=only is not None or not last)
            calls = own_calls(conn, path.stem, path, transcript.calls)
            # A first turn may simply still be running, so wait for silence.
            first = path.stem in unstopped
            changed = update_session_usage(
                conn, machine_id, path.stem, calls, record_interrupted=idle or not first,
                origin=_transcript_origin(path) if first else (None, None),
                prompts=transcript.prompts)
            if changed and on_change:
                on_change(conn, changed)
            conn.commit()
        except (OSError, sqlite3.Error):
            conn.rollback()
            if only is not None:
                raise
            complete = False
            continue
        checked[path] = state
        total += len(changed)
    if only is None and complete and (total or now - last > INTERRUPTED_AFTER):
        set_meta(conn, TRANSCRIPTS_READ_KEY, str(now))
        conn.commit()
    return total


def _copy_permissions(source: Path, target: Path) -> None:
    """Make ``target`` exactly as accessible as ``source``, where possible."""
    if os.name != "nt":
        try:
            os.chmod(target, stat.S_IMODE(source.stat().st_mode))
        except OSError:
            pass  # stays owner-only
        return
    # On Windows the mode is no more than a read-only flag; who may read the
    # file is in its access-control list.
    import ctypes
    from ctypes import wintypes
    advapi32, acl = ctypes.WinDLL("advapi32"), 4  # DACL_SECURITY_INFORMATION
    size = wintypes.DWORD()
    advapi32.GetFileSecurityW(str(source), acl, None, 0, ctypes.byref(size))
    descriptor = ctypes.create_string_buffer(size.value)
    if advapi32.GetFileSecurityW(str(source), acl, descriptor, size, ctypes.byref(size)):
        advapi32.SetFileSecurityW(str(target), acl, descriptor)


def _replace_file(path: Path, content: bytes, permissions_of: Path) -> None:
    """Atomically put ``content`` at ``path``.

    settings.json can hold API keys, so the temporary file starts out
    owner-only (mkstemp) and gets the final permissions before any content.
    """
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            if permissions_of.exists():
                _copy_permissions(permissions_of, Path(tmp_name))
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def write_json_atomic(path: Path, payload, backup: bool = True) -> None:
    """Atomically (re)write a JSON config file, snapshotting the old version.

    settings.json is read-modify-written by several tools (this app, Claude
    Code itself, the installer). A truncate-then-write loses the *entire*
    file -- hooks, permissions, every other tool's settings -- on a crash or
    power loss mid-write. So: serialize to a temp file in the same directory
    (same filesystem), fsync it, and os.replace() it over the target, which
    is atomic on POSIX and Windows. The previous content is kept alongside
    as ``<name>.bak`` so a bad write is recoverable by hand.

    ponytail: Claude Code takes no cooperative lock, so a concurrent
    read-modify-write can still lose the other writer's *keys* (last save
    wins, prior content recoverable from ``<name>.bak``); true mutual
    exclusion would require every writer -- including Claude Code -- to lock.
    """
    content = (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    # Follow a symlink (dotfile managers use them) instead of replacing it.
    target = Path(os.path.realpath(path))
    if backup:
        try:
            _replace_file(Path(f"{path}.bak"), target.read_bytes(), permissions_of=target)
        except OSError:
            pass  # snapshot is best-effort recovery aid, not the fix itself
    _replace_file(target, content, permissions_of=target)
