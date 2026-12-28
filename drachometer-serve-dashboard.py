#!/usr/bin/env python3
"""Minimal HTTP server that serves drachometer-dashboard.html, drachometer.db,
SSE live-refresh, and a loopback-only mesh control API for the dashboard.

The mesh control API (``/mesh/api/*``), ``/health``, and ``/shutdown`` are bound
to 127.0.0.1 only. They let the dashboard configure the LAN mesh (scan, create,
join, leave, live status) and let the installer detect and gracefully stop a
prior running instance before it overwrites files.
"""

import contextlib
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import HTTPServer, SimpleHTTPRequestHandler
from socketserver import ThreadingMixIn
from pathlib import Path
from urllib.parse import unquote, urlparse

PORT = 9873
SCRIPT_DIR = Path(__file__).resolve().parent
DB_PATH = Path.home() / ".claude" / "drachometer.db"
SETTINGS_PATH = Path.home() / ".claude" / "settings.json"
PID_PATH = Path.home() / ".claude" / "drachometer-dashboard.pid"
TRANSCRIPT_CHECK_SECONDS = 300

# Optional mesh replication; absence leaves the loopback dashboard server unchanged.
sys.path.insert(0, str(SCRIPT_DIR))
try:
    import drachometer_mesh as mesh
except Exception:
    mesh = None

# Shared atomic settings.json writer (ships in the same install directory).
import drachometer_common as common  # noqa: E402

# -- request provenance ------------------------------------------------------ #
# The server binds 127.0.0.1 only, but the browser is the vector: any web page
# in any local browser can no-preflight-POST these endpoints (CSRF), and DNS
# rebinding makes an attacker's page *be* a same-host client with a hostile
# Host header. So every request must carry a loopback Host, and everything a
# browser could send (all POSTs, the DB download) must additionally prove
# same-origin. This closes the origin check deferred in todo.md.
_ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
_ALLOWED_ORIGINS = {f"http://127.0.0.1:{PORT}", f"http://localhost:{PORT}"}


# -- repository root + full-name resolution (for the Repositories tab) ------- #
# The dashboard groups usage by repository root rather than raw cwd, so a
# repo's subdirectories roll up into the repo. Only the server can ask git
# (the dashboard is a browser page), so it exposes /api/repo-roots. Results
# are cached for the life of the process: a directory's repo root essentially
# never changes, and re-running git on every reload would be wasteful. Only
# found roots are cached; a timeout, or a directory that later becomes a repo,
# must not stick until the server restarts.
_repo_root_cache: dict[str, str] = {}
_repo_root_lock = threading.Lock()

# "Could not check this directory", as opposed to None: "git says it is not in
# a repository". The dashboard hides the latter, so mixing them up loses usage.
UNRESOLVED = object()

RETENTION_DAYS_MAX = 36500  # a century; far larger values overflow the date
REPO_ROOTS_MAX = 500  # per request; REPO_ROOTS_BATCH in the dashboard matches


def _run_git(cwd: str, *args: str) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(
            ["git", "-C", cwd, *args],
            # git prints UTF-8 whatever the Windows code page is.
            capture_output=True, encoding="utf-8", errors="replace", timeout=5,
            env={**os.environ, "LC_ALL": "C"},  # error text is matched below
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


# UNC hosts that are this machine (WSL file systems), not the network.
_LOCAL_UNC_HOSTS = {"wsl.localhost", "wsl$"}


def _is_network_path(path: str) -> bool:
    """True for UNC paths. cwds can come from mesh peers or an imported
    database, and merely opening ``\\\\host\\share`` makes Windows connect to
    that host and may offer it the user's credentials."""
    normalized = path.replace("\\", "/")
    if not normalized.startswith("//"):
        return False
    return normalized[2:].split("/", 1)[0].lower() not in _LOCAL_UNC_HOSTS


def _resolve_repo_root(cwd: str) -> object:
    """Return the git repository containing ``cwd``, None if git confirms it
    is not inside one, or UNRESOLVED if that cannot be determined here (deleted
    directories, directories on other mesh nodes, network paths, git errors)."""
    if _is_network_path(cwd) or not os.path.isdir(cwd):
        return UNRESOLVED
    proc = _run_git(cwd, "rev-parse", "--show-toplevel")
    if proc is None:
        return UNRESOLVED
    if proc.returncode == 0:
        return proc.stdout.strip() or UNRESOLVED
    # Matched with the "(or any": a worktree whose main repository is gone
    # says "not a git repository: <path>", and that usage should stay visible.
    if "not a git repository (or any" in proc.stderr:
        return None
    return UNRESOLVED


def _resolve_repo_roots(cwds: list) -> dict:
    roots: dict[str, object] = {}
    uncached: list[str] = []
    with _repo_root_lock:
        for cwd in cwds:
            if cwd in _repo_root_cache:
                roots[cwd] = _repo_root_cache[cwd]
            else:
                uncached.append(cwd)
    if uncached:
        with ThreadPoolExecutor(max_workers=8) as pool:
            resolved = dict(zip(uncached, pool.map(_resolve_repo_root, uncached)))
        with _repo_root_lock:
            _repo_root_cache.update({c: r for c, r in resolved.items() if isinstance(r, str)})
        roots.update(resolved)
    return roots


# Full names (host/owner/repo, from the origin remote) resolve per repo *root*,
# so every cwd inside the same repo shares one cached answer.
_repo_name_cache: dict[str, str] = {}
_repo_name_lock = threading.Lock()


def _azure_devops_segments(host: str, segments: list[str]) -> list[str]:
    """``[org, project, repo]`` for any of Azure DevOps' clone URL forms, so
    clones made over https, ssh, or the old visualstudio.com host match."""
    if segments[:1] == ["v3"]:  # ssh: v3/org/project/repo
        return segments[1:]
    if host.endswith(".visualstudio.com"):
        segments = [host.split(".")[0]] + [s for s in segments if s != "DefaultCollection"]
    if "_git" in segments:
        split = segments.index("_git")
        owner, repo = segments[:split], segments[split + 1:]
        if len(owner) == 1:  # the project's default repo: org/_git/repo
            owner = owner + repo
        return owner + repo
    return segments


_DEFAULT_GIT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}


def _repo_full_name_from_url(url: str | None) -> str | None:
    """Extract ``host/owner/name`` from a git remote URL (https, ssh, or the
    scp-like ``git@host:owner/name.git`` form). Returns None for anything that
    does not look like a hosted owner/name repository (local paths, bare
    hosts, file remotes). The result is the grouping key, so it keeps the host
    and every path level: shortening it would merge unrelated repositories."""
    if not url:
        return None
    url = url.strip()
    scp = re.match(r"^[^/@:]+@(?P<host>[^:/]+):(?P<path>.+?)/?$", url)
    if scp:
        host, path = scp.group("host"), scp.group("path")
    elif "://" in url:
        try:
            parsed = urlparse(url)
            port = parsed.port
        except ValueError:
            return None
        if parsed.scheme == "file":  # a local mirror, not a hosted repo
            return None
        host, path = parsed.hostname or "", parsed.path
        # Another port on the same host can be another git server.
        if host and port and port != _DEFAULT_GIT_PORTS.get(parsed.scheme):
            host = f"{host}:{port}"
    else:
        return None
    host = host.lower()
    segments = [unquote(seg) for seg in path.split("/") if seg]
    if host in ("dev.azure.com", "ssh.dev.azure.com") or host.endswith(".visualstudio.com"):
        segments = _azure_devops_segments(host, segments)
        host = "dev.azure.com"
    else:
        segments = [seg for seg in segments if seg != "_git"]  # Azure DevOps Server
    if not host or len(segments) < 2:
        return None
    repo = segments[-1]
    if repo.endswith(".git"):
        repo = repo[: -len(".git")]
    if not repo:
        return None
    return "/".join([host, *segments[:-1], repo])


def _resolve_repo_name(root: str) -> str | None:
    """The repository's full name (``host/owner/name``) from its origin
    remote, or None when the repo has no origin or its URL does not name a
    hosted repository."""
    if _is_network_path(root):
        return None
    proc = _run_git(root, "remote", "get-url", "origin")
    if proc is None or proc.returncode != 0:
        return None
    return _repo_full_name_from_url(proc.stdout)


def _resolve_repo_names(roots_by_cwd: dict) -> dict:
    """Full names for the given cwd->root mapping, keyed by cwd like
    ``_resolve_repo_roots``' result. cwd entries without a root get None."""
    with _repo_name_lock:
        needed = [r for r in set(roots_by_cwd.values()) if r and r not in _repo_name_cache]
    if needed:
        with ThreadPoolExecutor(max_workers=8) as pool:
            resolved = dict(zip(needed, pool.map(_resolve_repo_name, needed)))
        with _repo_name_lock:
            _repo_name_cache.update({r: n for r, n in resolved.items() if n})
    return {
        cwd: _repo_name_cache.get(root) if root else None
        for cwd, root in roots_by_cwd.items()
    }


def _app_version() -> str:
    try:
        data = json.loads((SCRIPT_DIR / "drachometer-version.json").read_text(encoding="utf-8"))
        return str(data.get("version", ""))
    except (OSError, json.JSONDecodeError, ValueError):
        return ""


# Tracks the last-known mtime of the DB file; SSE clients poll this.
_db_mtime = 0.0
_db_mtime_lock = threading.Lock()


def _checkpoint_wal():
    """Flush committed WAL pages into the main file before serving raw bytes.

    ``/drachometer.db`` sends the main file's bytes directly; in WAL mode that
    file lags behind reality until a checkpoint happens, so without this a
    client can refetch right after an SSE "refresh" and still get a snapshot
    missing the very writes that triggered the refresh. PASSIVE only flushes
    what it can without blocking concurrent readers/writers, so it's safe to
    run on every request.
    """
    try:
        conn = sqlite3.connect(str(DB_PATH), timeout=2)
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _watch_db():
    """Background thread: update _db_mtime when the DB file changes.

    The DB runs in WAL mode, so ordinary writes land in the ``-wal`` sidecar
    and don't touch the main file's mtime until SQLite gets around to an
    autocheckpoint -- which can be minutes away under light write volume.
    Watching only the main file's mtime left the dashboard's SSE refresh
    silently stuck for as long as the wal file was under the autocheckpoint
    threshold, even while turns kept being recorded. Watching the wal file's
    mtime too makes every write visible immediately.
    """
    global _db_mtime
    wal_path = DB_PATH.with_name(DB_PATH.name + "-wal")
    while True:
        try:
            mt = DB_PATH.stat().st_mtime if DB_PATH.exists() else 0.0
            if wal_path.exists():
                mt = max(mt, wal_path.stat().st_mtime)
            with _db_mtime_lock:
                _db_mtime = mt
        except OSError:
            pass
        time.sleep(1)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(SCRIPT_DIR), **kwargs)

    # -- helpers ------------------------------------------------------------ #
    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8")) or {}
        except (json.JSONDecodeError, ValueError):
            return {}

    def _host_allowed(self) -> bool:
        return self.headers.get("Host", "") in _ALLOWED_HOSTS

    def _same_origin(self) -> bool:
        """True when the request provably originates from the dashboard page.

        Browsers attach ``Sec-Fetch-Site`` to every request and ``Origin`` to
        (at least) all POSTs, so a cross-site page fails both checks. A request
        with neither header cannot come from a browser and is rejected too --
        non-browser callers (the installer, curl) must send ``Origin``.
        ponytail: this also blocks direct address-bar downloads of
        /drachometer.db (``Sec-Fetch-Site: none``) and pre-2020 browsers
        without Fetch Metadata; the dashboard needs a modern browser anyway.
        """
        origin = self.headers.get("Origin")
        if origin is not None:
            return origin in _ALLOWED_ORIGINS
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            return site == "same-origin"
        return False

    # -- user preferences (stored in ~/.claude/settings.json) --------------- #
    # The retention key lives at the top level of settings.json because that is
    # where the hook already looks for it (token_usage_retention_days).
    def _read_preferences(self) -> dict:
        try:
            # utf-8-sig: Windows PowerShell 5 saves UTF-8 files with a BOM.
            settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError):
            settings = {}
        if not isinstance(settings, dict):
            settings = {}
        retention = settings.get("token_usage_retention_days")
        by_name = bool(settings.get("group_repos_by_name"))
        return {"token_usage_retention_days": retention, "group_repos_by_name": by_name}

    def _write_preferences(self, body: dict) -> dict:
        # Merge-style: only keys present in the body change, so saving the
        # repo-grouping toggle does not clobber retention (and vice versa).
        updates: dict = {}
        if "token_usage_retention_days" in body:
            value = body.get("token_usage_retention_days")
            if value is None or value == "":
                days = None  # empty clears the preference (keep everything)
            else:
                try:
                    days = int(str(value).strip())
                except (TypeError, ValueError):
                    return {"ok": False, "error": "retention must be a non-negative number of days"}
                if days < 0:
                    return {"ok": False, "error": "retention must be a non-negative number of days"}
                if days > RETENTION_DAYS_MAX:
                    return {"ok": False, "error": f"retention can be at most {RETENTION_DAYS_MAX} days"}
                if days == 0:
                    # 0 means "keep everything" (a 0-day cutoff would purge all
                    # records), so store it the same as cleared.
                    days = None
            updates["token_usage_retention_days"] = days
        if "group_repos_by_name" in body:
            updates["group_repos_by_name"] = bool(body.get("group_repos_by_name"))
        try:
            if SETTINGS_PATH.exists():
                settings = json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
            else:
                settings = {}
            if not isinstance(settings, dict):
                return {"ok": False, "error": "Not saved: settings.json is not a JSON object."}
            for key, value in updates.items():
                if value is None:
                    settings.pop(key, None)
                else:
                    settings[key] = value
            common.write_json_atomic(SETTINGS_PATH, settings)
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        except ValueError as exc:  # malformed JSON or not UTF-8
            return {"ok": False, "error": f"Not saved: settings.json is not valid JSON ({exc})."}
        return {"ok": True, **updates}

    # -- routing ------------------------------------------------------------ #
    def do_GET(self):
        path = self.path.split("?")[0]

        if not self._host_allowed():
            self.send_error(403, "Forbidden host")
            return
        if path == "/drachometer.db" and not self._same_origin():
            self.send_error(403, "Cross-origin database download")
            return

        if path == "/drachometer.db":
            if DB_PATH.exists():
                _checkpoint_wal()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                data = DB_PATH.read_bytes()
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404, "Database not found")
            return

        if path == "/events":
            self._handle_sse()
            return

        if path == "/health":
            self._send_json({"app": "drachometer", "version": _app_version(),
                             "pid": os.getpid(), "mesh": mesh is not None})
            return

        if path == "/mesh/api/status":
            self._send_json(mesh.runtime_status() if mesh else {"available": False})
            return

        if path == "/mesh/api/scan":
            if not mesh:
                self._send_json({"available": False}, status=200)
                return
            try:
                self._send_json(mesh.discover_meshes())
            except Exception as exc:  # scanning is best-effort
                self._send_json({"available": True, "error": str(exc), "meshes": []})
            return

        if path == "/mesh/api/interfaces":
            # Detected NICs/subnets plus the current listener binding, for the
            # dashboard's listen-interface selector.
            if not mesh:
                self._send_json({"available": False}, status=200)
                return
            try:
                cfg = mesh.load_config() or {}
                interfaces = [
                    {"ip": ip, "prefix": prefix,
                     "subnet": str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False))}
                    for ip, prefix in mesh.list_local_interfaces()
                ]
                self._send_json({
                    "available": True,
                    "interfaces": interfaces,
                    "listen_host": cfg.get("listen_host", "0.0.0.0"),
                    "listen_port": int(cfg.get("listen_port", mesh.DEFAULT_PORT)),
                })
            except Exception as exc:
                self._send_json({"available": True, "error": str(exc), "interfaces": []})
            return

        if path == "/api/preferences":
            self._send_json(self._read_preferences())
            return

        super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]

        if not self._host_allowed():
            self.send_error(403, "Forbidden host")
            return
        if not self._same_origin():
            self.send_error(403, "Cross-origin request")
            return

        if path == "/shutdown":
            self._send_json({"ok": True, "stopping": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return

        if path.startswith("/mesh/api/"):
            if not mesh:
                self._send_json({"available": False, "error": "mesh module unavailable"}, status=503)
                return
            body = self._read_json_body()
            try:
                if path == "/mesh/api/create":
                    result = mesh.create_mesh_runtime(
                        name=body.get("name"),
                        port=int(body.get("port") or mesh.DEFAULT_PORT),
                        advertise=body.get("advertise"),
                        peers=body.get("peers") or [],
                    )
                    self._send_json({"ok": True, **result})
                    return
                if path == "/mesh/api/join":
                    mesh_id = body.get("mesh_id")
                    if not mesh_id and body.get("name") and body.get("suffix"):
                        mesh_id = f"{body['name']}-{body['suffix']}"
                    if not mesh_id:
                        self._send_json({"ok": False, "error": "mesh_id (or name + suffix) required"}, status=400)
                        return
                    result = mesh.join_mesh_runtime(
                        mesh_id=mesh_id,
                        port=int(body.get("port") or mesh.DEFAULT_PORT),
                        advertise=body.get("advertise"),
                        peers=body.get("peers") or [],
                    )
                    self._send_json({"ok": True, **result})
                    return
                if path == "/mesh/api/leave":
                    self._send_json({"ok": True, **mesh.leave_mesh()})
                    return
                if path == "/mesh/api/listen":
                    self._send_json(mesh.set_listen_host(body.get("listen_host")))
                    return
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=500)
                return
            self._send_json({"ok": False, "error": "unknown endpoint"}, status=404)
            return

        if path == "/api/repo-roots":
            cwds = self._read_json_body().get("cwds")
            if not isinstance(cwds, list):
                self._send_json({"ok": False, "error": "cwds must be a list"}, status=400)
                return
            valid = [c for c in cwds if isinstance(c, str) and c][:REPO_ROOTS_MAX]
            # Directories that could not be checked are left out of the answer.
            roots = {c: r for c, r in _resolve_repo_roots(valid).items() if r is not UNRESOLVED}
            self._send_json({"ok": True, "roots": roots, "names": _resolve_repo_names(roots)})
            return

        if path == "/api/preferences":
            self._send_json(self._write_preferences(self._read_json_body()))
            return

        self.send_error(404, "Not found")

    def _handle_sse(self):
        """Server-Sent Events endpoint. Sends a 'refresh' event when DB mtime changes."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        last_sent = 0.0
        try:
            while True:
                with _db_mtime_lock:
                    current = _db_mtime
                if current > last_sent:
                    last_sent = current
                    self.wfile.write(f"data: {current}\n\n".encode())
                    self.wfile.flush()
                time.sleep(2)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, format, *args):
        pass


def _write_pid_file():
    try:
        PID_PATH.write_text(json.dumps({"pid": os.getpid(), "version": _app_version(),
                                        "port": PORT}) + "\n", encoding="utf-8")
    except OSError:
        pass


def _remove_pid_file():
    try:
        PID_PATH.unlink()
    except OSError:
        pass


def _complete_usage() -> None:
    """Keep recorded usage complete: read what transcripts gained after the
    hook ran, and at first start repair turns recorded by older releases."""
    def replicate(conn, turn_ids):
        if mesh is not None and mesh.is_enabled():
            mesh.emit_turns(conn, turn_ids, late=True)

    checked: dict = {}
    while True:
        try:
            if DB_PATH.exists():
                with contextlib.closing(sqlite3.connect(DB_PATH, timeout=5.0)) as conn:
                    machine_id = common.prepare_database(conn)["machine_id"]
                    common.catch_up_with_transcripts(conn, machine_id, checked, replicate)
        except Exception as exc:  # try again next time
            print(f"Could not read transcripts: {exc}", file=sys.stderr)
        time.sleep(TRANSCRIPT_CHECK_SECONDS)


class DashboardServer(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    # Hooks that run at the same moment each start a server, and only one may
    # get the port. On Windows this option would let all of them have it.
    allow_reuse_address = os.name != "nt"


def main():
    watcher = threading.Thread(target=_watch_db, daemon=True)
    watcher.start()

    # Bring the database up to date before serving it: after an upgrade this
    # process can start before the hook has run.
    if DB_PATH.exists():
        try:
            with contextlib.closing(sqlite3.connect(DB_PATH, timeout=5.0)) as conn:
                common.prepare_database(conn)
        except (sqlite3.Error, OSError) as exc:
            print(f"Could not prepare the database: {exc}", file=sys.stderr)

    # Start mesh replication if the user has enabled it. The mesh listener binds
    # its own LAN-facing port; this dashboard server stays loopback-only.
    if mesh is not None:
        try:
            if mesh.start_mesh(_app_version()):
                print("Mesh replication active.")
        except Exception:
            pass

    try:
        server = DashboardServer(("127.0.0.1", PORT), Handler)
    except OSError:
        sys.exit(0)
    _write_pid_file()
    threading.Thread(target=_complete_usage, daemon=True).start()
    print(f"Serving dashboard at http://localhost:{PORT}/drachometer-dashboard.html")
    try:
        server.serve_forever()
    finally:
        _remove_pid_file()


if __name__ == "__main__":
    main()
