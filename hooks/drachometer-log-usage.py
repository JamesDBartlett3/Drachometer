#!/usr/bin/env python3
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Both helpers are importable from the same directory the installer copies all
# files into. drachometer_common (pricing, model inference, base schema) is
# required; the mesh module is optional -- its absence (or any import error)
# leaves logging fully functional as a single-node tracker.
_HOOK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(_HOOK_DIR))
# In a repo checkout the helper modules sit one level up (hooks/ vs. root);
# installed layouts have everything in the same directory, so this is a no-op.
sys.path.insert(1, str(_HOOK_DIR.parent))
try:
    import drachometer_common as common
except Exception as exc:  # never block Claude Code, but make the cause findable
    print(f"drachometer hook: drachometer_common unavailable: {exc}", file=sys.stderr)
    raise SystemExit(0)

try:
    import drachometer_mesh as mesh
except Exception:
    mesh = None

DB_PATH = Path.home() / ".claude" / "drachometer.db"
SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
LOG_PATH = Path.home() / ".claude" / "drachometer-hook.log"
# Running user-message counts per transcript, so the hot PostToolUse path does
# not re-read and re-parse the whole (unboundedly growing) transcript on every
# tool call. Only the tail appended since the last hook run is parsed.
TURN_STATE_PATH = Path.home() / ".claude" / "drachometer-turn-state.json"
LEGACY_DASHBOARD_SERVER = Path.home() / ".claude" / "hooks" / "drachometer-serve-report.py"
DASHBOARD_SERVER = Path.home() / ".claude" / "hooks" / "drachometer" / "drachometer-serve-dashboard.py"
DASHBOARD_PORT = 9873


def hook_log(message: str, level: str = "error", **fields) -> None:
    """Append a JSON log line to ~/.claude/drachometer-hook.log.

    The hook used to swallow every exception silently, which made a broken
    install undiagnosable. Errors are rare and the file stays tiny; write
    failures are still swallowed because there is nowhere else to report them.
    """
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "message": message,
    }
    entry.update(fields)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
    except OSError:
        pass


def ensure_dashboard_server() -> None:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", DASHBOARD_PORT)) == 0:
            return
    server_path = DASHBOARD_SERVER if DASHBOARD_SERVER.exists() else LEGACY_DASHBOARD_SERVER
    if server_path.exists():
        subprocess.Popen(
            [sys.executable, str(server_path)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0)
                        | getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )


def parse_retention_days(value: object) -> int | None:
    """Parse a retention window in days; None disables purging entirely.

    0 is treated as disabled, never as a 0-day window: a 0-day cutoff is
    "everything recorded before now", which would wipe the whole history on
    the next hook run. The dashboard's retention field documents 0 as "keep
    everything", and the mesh's compact_oplog treats retention_days <= 0 as
    disabled -- this keeps all three consistent.
    """
    if value is None:
        return None
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return days if days > 0 else None


def get_retention_days() -> int | None:
    env_days = parse_retention_days(os.getenv("TOKEN_USAGE_RETENTION_DAYS"))
    if env_days is not None:
        return env_days
    try:
        if SETTINGS_PATH.exists():
            settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
            return parse_retention_days(settings.get("token_usage_retention_days"))
    except Exception:
        pass
    return None


def purge_old_records(conn: sqlite3.Connection, retention_days: int) -> None:
    if retention_days <= 0:
        # Guard, not just parse: a 0-day cutoff is "everything recorded
        # before now", i.e. delete all records. 0 means keep everything.
        return
    # Whole UTC hours only, so an hour's detail is either complete or replaced
    # by its total. "2026-12-24T21:" sorts just before every timestamp in 21:xx.
    oldest = datetime.now(timezone.utc) - timedelta(days=retention_days)
    cutoff = common.hour_of(oldest.isoformat()) + ":"
    if conn.execute("SELECT 1 FROM turns WHERE recorded_at < ? LIMIT 1", (cutoff,)).fetchone():
        common.save_totals_before_purge(conn, cutoff)
    conn.execute("DELETE FROM tool_calls WHERE recorded_at < ?", (cutoff,))
    conn.execute("DELETE FROM turns WHERE recorded_at < ?", (cutoff,))
    # The oplog must age out on the same window: it re-projects deleted
    # turns/tool_calls on the next mesh gossip round (a peer still holding the
    # events would re-feed them). Recording the watermark also tells
    # anti-entropy never to re-pull events this old from peers.
    try:
        conn.execute("DELETE FROM oplog WHERE created_at < ?", (cutoff,))
        # Advance-only watermark (never moves back if retention is loosened
        # later); same key/upsert as drachometer_mesh.record_compaction_watermark.
        conn.execute(
            """INSERT INTO mesh_meta(key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value
               WHERE excluded.value > mesh_meta.value""",
            (common.PURGED_BEFORE_KEY, cutoff),
        )
    except sqlite3.OperationalError:
        pass  # pre-mesh database without oplog/mesh_meta; nothing to age out
    try:
        # The watermark now covers these, so the per-event list can shrink.
        conn.execute("DELETE FROM oplog_compacted WHERE created_at < ?", (cutoff,))
    except sqlite3.OperationalError:
        pass  # no compaction table yet
    conn.commit()


def get_transcript_info(transcript_path: str) -> dict:
    """Extract model, usage, stop_reason, and the user-message count in one pass.

    Sums usage across unique assistant API calls (by message ID) in the
    last turn (after the final user message).  The transcript contains
    multiple streaming snapshots per API response (same ``message.id``),
    so we deduplicate — only the *last* snapshot of each message is kept.

    The user-message count is what ``turn-N`` turn ids are derived from;
    reading and parsing the transcript once for both jobs halves the cost
    of every Stop hook on long sessions.
    """
    info: dict = {
        "model": None,
        "usage": {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        },
        "stop_reason": None,
        "turn_count": 0,
    }
    try:
        p = Path(transcript_path)
        if not p.exists():
            return info

        # Collect per-message-id usage for the current (last) turn.
        # On each user message we reset.  Within a turn, multiple API
        # calls have distinct message IDs; streaming duplicates share
        # the same ID and we keep the last occurrence.
        seen: dict[str, dict] = {}   # msg_id -> usage dict
        model = None
        stop_reason = None
        turn_count = 0

        for line in p.read_text(encoding="utf-8").splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            # One prefilter for both jobs before JSON parsing.
            if '"type"' not in line_s and '"model"' not in line_s:
                continue
            try:
                obj = json.loads(line_s)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            if obj.get("type") == "user":
                turn_count += 1
                seen.clear()
                model = None
                stop_reason = None
                continue
            msg = obj.get("message") or {}
            if not msg.get("model"):
                continue
            model = msg["model"]
            stop_reason = msg.get("stop_reason")
            u = msg.get("usage") or {}
            msg_id = msg.get("id") or id(line)  # fallback for missing id
            seen[msg_id] = {
                "input_tokens": u.get("input_tokens", 0),
                "output_tokens": u.get("output_tokens", 0),
                "cache_read_input_tokens": u.get("cache_read_input_tokens", 0),
                "cache_creation_input_tokens": u.get("cache_creation_input_tokens", 0),
            }

        # Sum across unique API calls in this turn
        info["model"] = model
        info["stop_reason"] = stop_reason
        info["turn_count"] = turn_count
        for u in seen.values():
            info["usage"]["input_tokens"] += u["input_tokens"]
            info["usage"]["output_tokens"] += u["output_tokens"]
            info["usage"]["cache_read_input_tokens"] += u["cache_read_input_tokens"]
            info["usage"]["cache_creation_input_tokens"] += u["cache_creation_input_tokens"]
    except Exception as exc:
        hook_log("transcript parse failed", level="warning", error=str(exc),
                 transcript=transcript_path)
    return info


def get_git_branch(cwd: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "branch", "--show-current"],
            capture_output=True, text=True, timeout=3,
        )
        branch = result.stdout.strip()
        return branch or None
    except Exception:
        return None


def _load_turn_state() -> dict:
    try:
        state = json.loads(TURN_STATE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_turn_state(state: dict) -> None:
    # Entries are per transcript path; cap the file by dropping the oldest
    # half (dict order approximates least-recently-used: live sessions are
    # re-inserted on every update).
    # ponytail: a lost/corrupted state file is self-healing (the next count
    # falls back to a full parse), so no locking or fsync here.
    if len(state) > 512:
        state = dict(list(state.items())[-256:])
    tmp = TURN_STATE_PATH.with_name(f"{TURN_STATE_PATH.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(state), encoding="utf-8")
        os.replace(tmp, TURN_STATE_PATH)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass


def _count_user_messages(transcript: str) -> int | None:
    """Count user messages in a transcript, incrementally.

    PostToolUse fires per tool call and used to re-read and JSON-parse the
    entire transcript each time -- O(session length) per call, seconds of
    stall on long agentic sessions. Persists (byte offset, count) per
    transcript path, so when the file has only grown (the normal case) only
    the appended tail is parsed; truncation/rotation falls back to a full
    parse. Counting rules are identical to get_transcript_info's so the
    turn-N ids stay consistent between PostToolUse and Stop.
    """
    p = Path(transcript)
    try:
        size = p.stat().st_size
    except OSError:
        return None
    state = _load_turn_state()
    entry = state.get(str(p))
    offset = entry.get("offset", 0) if isinstance(entry, dict) else 0
    count = entry.get("count", 0) if isinstance(entry, dict) else 0
    if not isinstance(offset, int) or not isinstance(count, int) or not 0 <= offset <= size:
        offset, count = 0, 0
    try:
        with p.open("rb") as fh:
            fh.seek(offset)
            tail = fh.read()
    except OSError as exc:
        hook_log("transcript read failed", level="warning", error=str(exc),
                 transcript=transcript)
        return None
    # Count complete lines only: the transcript is being written concurrently,
    # and a trailing partial line must be re-read (not skipped) next time.
    nl = tail.rfind(b"\n")
    if nl == -1:
        complete, consumed = b"", 0  # nothing newline-terminated yet
    else:
        complete, consumed = tail[: nl + 1], nl + 1
    for line in complete.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or '"type"' not in line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(obj, dict) and obj.get("type") == "user":
            count += 1
    if consumed or entry is None:
        state[str(p)] = {"offset": offset + consumed, "count": count}
        _save_turn_state(state)
    return count


def derive_turn_id(payload: dict, turn_count: int | None = None) -> str:
    """Stable per-turn ID: ``turn-<user message count>``.

    Counts user messages in the transcript with proper JSON parsing so that
    the string '"type":"user"' appearing inside tool output or assistant
    content is not mis-counted as a user message boundary. Callers that have
    already parsed the transcript (Stop hooks) pass ``turn_count`` so the
    file is never read twice; everyone else pays only for the transcript
    tail appended since the previous hook run.
    """
    turn_id = payload.get("turn_id")
    if turn_id:
        return str(turn_id)

    if turn_count is None:
        transcript = payload.get("transcript_path", "")
        if transcript:
            turn_count = _count_user_messages(transcript)
    if turn_count:
        return f"turn-{turn_count}"
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")


def mesh_is_enabled() -> bool:
    try:
        return mesh is not None and mesh.is_enabled()
    except Exception:
        return False


def handle_stop(conn: sqlite3.Connection, payload: dict, machine_id: str,
                replicate: bool = False) -> None:
    session_id = payload.get("session_id", "unknown")
    now = datetime.now(timezone.utc).isoformat()
    cwd = payload.get("cwd")
    git_branch = get_git_branch(cwd) if cwd else None
    transcript = payload.get("transcript_path", "")
    message = payload.get("message") or {}
    t_info = get_transcript_info(transcript) if transcript else {"model": None, "usage": {}, "stop_reason": None, "turn_count": 0}
    # The transcript was parsed once above; reuse its user-message count for
    # the turn id instead of re-reading (and re-parsing) the whole file.
    turn_id = derive_turn_id(payload, t_info.get("turn_count"))
    model = t_info["model"] or payload.get("model") or message.get("model")
    model_id = common.ensure_model_row(conn, model)
    usage = t_info["usage"] if transcript else (payload.get("usage") or message.get("usage") or {})
    stop_reason = t_info["stop_reason"] or payload.get("stop_reason") or message.get("stop_reason")

    # Stop can fire again for the same turn, which moves it to a later hour.
    previous = conn.execute(
        "SELECT recorded_at FROM turns WHERE session_id = ? AND turn_id = ?",
        (session_id, turn_id),
    ).fetchone()
    turn = {
        "session_id":            session_id,
        "turn_id":               turn_id,
        "recorded_at":           now,
        "stop_reason":           stop_reason,
        "input_tokens":          usage.get("input_tokens", 0),
        "output_tokens":         usage.get("output_tokens", 0),
        "cache_read_tokens":     usage.get("cache_read_input_tokens", 0),
        "cache_creation_tokens": usage.get("cache_creation_input_tokens", 0),
        "cwd":                   cwd,
        "git_branch":            git_branch,
        "machine_id":            machine_id,
    }
    conn.execute("""
        INSERT INTO turns (
            session_id, turn_id, recorded_at, stop_reason,
            input_tokens, output_tokens,
            cache_read_tokens, cache_creation_tokens,
            cwd, git_branch, model_id, machine_id, session_start
        ) VALUES (
            :session_id, :turn_id, :recorded_at, :stop_reason,
            :input_tokens, :output_tokens,
            :cache_read_tokens, :cache_creation_tokens,
            :cwd, :git_branch, :model_id, :machine_id,
            NOT EXISTS (SELECT 1 FROM turns WHERE session_id = :session_id)
        )
        ON CONFLICT(session_id, turn_id) DO UPDATE SET
            stop_reason           = excluded.stop_reason,
            recorded_at           = excluded.recorded_at,
            input_tokens          = excluded.input_tokens,
            output_tokens         = excluded.output_tokens,
            cache_read_tokens     = excluded.cache_read_tokens,
            cache_creation_tokens = excluded.cache_creation_tokens,
            cwd                   = excluded.cwd,
            git_branch            = excluded.git_branch,
            model_id              = excluded.model_id,
            machine_id            = excluded.machine_id
    """, {**turn, "model_id": model_id})

    # Every call in this session that has no turn yet ran since the previous
    # Stop, so it belongs to this turn. That includes calls from an interrupted
    # turn, which never gets a Stop of its own. Turn numbers can't be used: they
    # grow with every tool result, so a call's number differs from its turn's.
    turn_pk, turn["session_start"] = conn.execute(
        "SELECT id, session_start FROM turns WHERE session_id = ? AND turn_id = ?",
        (session_id, turn_id),
    ).fetchone()
    conn.execute("UPDATE tool_calls SET turn_pk = ? WHERE session_id = ? AND turn_pk IS NULL",
                 (turn_pk, session_id))
    turn["tool_counts"] = common.update_tool_counts(conn, turn_pk)

    hour = common.hour_of(now)
    common.refresh_hourly_totals(conn, machine_id, {hour})
    if previous and common.hour_of(previous[0]) != hour:
        common.refresh_hourly_totals(conn, machine_id, {common.hour_of(previous[0])}, force=True)

    if replicate and not common.is_synthetic_session(session_id):
        try:
            mesh.emit_event(conn, machine_id, "turn",
                            mesh.turn_payload({**turn, "model_key": model}))
        except Exception as exc:
            hook_log("mesh emit failed (turn)", error=str(exc), session_id=session_id)

    conn.commit()


def handle_post_tool_use(conn: sqlite3.Connection, payload: dict) -> None:
    session_id = payload.get("session_id", "unknown")
    turn_id = derive_turn_id(payload)
    now = datetime.now(timezone.utc).isoformat()

    tool = payload.get("tool") or {}
    tool_name  = tool.get("name")  or payload.get("tool_name")
    tool_input = tool.get("input") or payload.get("tool_input")

    result    = payload.get("tool_result") or payload.get("result") or {}
    # Use an explicit None check: a successful exit_code of 0 is falsy, so
    # `result.get("exit_code") or payload.get("exit_code")` would discard it.
    exit_code = result.get("exit_code")
    if exit_code is None:
        exit_code = payload.get("exit_code")
    error     = result.get("stderr")       or payload.get("error")

    # handle_stop attaches the call to its turn. The call itself, input
    # included, stays on this machine; others only receive per-turn counts.
    conn.execute("""
        INSERT INTO tool_calls (
            uid, session_id, turn_id, recorded_at,
            tool_name, tool_input, exit_code, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        uuid.uuid4().hex,
        session_id,
        turn_id,
        now,
        tool_name,
        json.dumps(tool_input) if tool_input is not None else None,
        exit_code,
        str(error) if error else None,
    ))
    conn.commit()


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("stop", "post-tool-use"):
        sys.exit(0)

    event = sys.argv[1]

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        sys.exit(0)

    conn = None
    try:
        # The hook fires on every turn and every tool call, so the schema is
        # prepared exactly once per database (PRAGMA user_version stamps it)
        # instead of re-running the full DDL + backfill on each invocation.
        conn = sqlite3.connect(DB_PATH, timeout=5.0)
        # WAL + a busy timeout let the hook write safely while the mesh
        # gossip daemon (a separate process) reads/applies concurrently.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        identity = common.prepare_database(conn)
        retention_days = get_retention_days()
        if retention_days is not None:
            try:
                purge_old_records(conn, retention_days)
            except Exception as exc:  # keep the old records and log this turn
                conn.rollback()
                hook_log("purge failed", error=repr(exc))
        if event == "stop":
            handle_stop(conn, payload, identity["machine_id"], replicate=mesh_is_enabled())
        elif event == "post-tool-use":
            handle_post_tool_use(conn, payload)
        conn.commit()
    except Exception as exc:
        hook_log("hook failed", error=repr(exc), event=event)
    finally:
        if conn is not None:
            conn.close()
    try:
        ensure_dashboard_server()
    except Exception as exc:
        hook_log("dashboard server launch failed", error=str(exc))


if __name__ == "__main__":
    main()
