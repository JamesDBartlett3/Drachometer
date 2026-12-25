#!/usr/bin/env python3
"""Tests for the dashboard server's repository-root resolution (the backend
of the Repositories tab's group-by-repo-root behavior)."""

import email.message
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# The server file uses dashes in its name, so it cannot be imported normally.
_SPEC = importlib.util.spec_from_file_location(
    "drachometer_serve_dashboard", ROOT / "drachometer-serve-dashboard.py"
)
server = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(server)


class PortTest(unittest.TestCase):
    def test_a_second_server_does_not_get_the_port(self):
        first = server.DashboardServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(first.server_close)
        with self.assertRaises(OSError):
            server.DashboardServer(first.server_address, server.Handler).server_close()


@unittest.skipIf(shutil.which("git") is None, "git not available")
class ResolveRepoRootTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        # Resolution results are cached for the life of the process; tests
        # create throwaway repos, so each starts from a clean cache.
        server._repo_root_cache.clear()
        server._repo_name_cache.clear()

    def _init_repo(self, path: Path) -> None:
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)

    def test_repo_and_subdirectory_resolve_to_the_same_root(self):
        repo = self.tmp / "repo"
        self._init_repo(repo)
        sub = repo / "src" / "deep"
        sub.mkdir(parents=True)
        expected = repo.resolve()
        for cwd in (repo, repo / "src", sub):
            with self.subTest(cwd=str(cwd)):
                root = server._resolve_repo_root(str(cwd))
                self.assertIsNotNone(root)
                self.assertEqual(Path(root).resolve(), expected)

    def test_directory_outside_any_repo_returns_none(self):
        plain = self.tmp / "not-a-repo"
        plain.mkdir()
        # Skip when a parent of the temp dir happens to be a git work tree.
        probe = server._resolve_repo_root(str(plain))
        if probe is not None:
            self.skipTest("temp directory sits inside a git repository")
        self.assertIsNone(server._resolve_repo_root(str(plain)))

    def test_nonexistent_path_is_unresolved_not_a_non_repo(self):
        # Mesh-replicated turns carry cwds from other machines. "Cannot check"
        # must stay distinct from "not a repo", which hides the usage.
        self.assertIs(
            server._resolve_repo_root(str(self.tmp / "does" / "not" / "exist")),
            server.UNRESOLVED,
        )

    def test_failed_or_slow_git_is_unresolved_and_not_cached(self):
        repo = self.tmp / "repo"
        self._init_repo(repo)
        timeout = subprocess.TimeoutExpired("git", 5)
        with mock.patch.object(server.subprocess, "run", side_effect=timeout):
            self.assertIs(server._resolve_repo_roots([str(repo)])[str(repo)], server.UNRESOLVED)
        # The next page load gets a fresh answer without a server restart.
        self.assertEqual(
            Path(server._resolve_repo_roots([str(repo)])[str(repo)]).resolve(), repo.resolve())

    def test_directory_that_becomes_a_repo_is_noticed(self):
        plain = self.tmp / "later"
        plain.mkdir()
        if server._resolve_repo_roots([str(plain)])[str(plain)] is not None:
            self.skipTest("temp directory sits inside a git repository")
        subprocess.run(["git", "init", "-q", str(plain)], check=True)
        self.assertIsInstance(server._resolve_repo_roots([str(plain)])[str(plain)], str)

    def test_non_ascii_paths_resolve(self):
        # UTF-8 for the first name is undecodable in Windows' cp1252, which
        # used to fail the request for every repository, not just this one.
        for name in ("\u00c1lvaro", "Jos\u00e9"):
            with self.subTest(name=ascii(name)):
                repo = self.tmp / name
                self._init_repo(repo)
                root = server._resolve_repo_root(str(repo))
                self.assertEqual(Path(root).resolve(), repo.resolve())

    def test_network_paths_never_reach_git_or_the_filesystem(self):
        # cwds can come from mesh peers; touching a UNC path makes Windows
        # connect to that host and may offer the user's credentials.
        touched = AssertionError("network path was touched")
        with mock.patch.object(server.subprocess, "run", side_effect=touched), \
                mock.patch.object(server.os.path, "isdir", side_effect=touched):
            for cwd in ("\\\\evil\\share\\x", "//evil/share/x", "/\\evil/share",
                        "\\\\?\\UNC\\evil\\share", "//./UNC/evil/share", "///evil/share"):
                with self.subTest(cwd=cwd):
                    self.assertIs(server._resolve_repo_root(cwd), server.UNRESOLVED)
                    self.assertIsNone(server._resolve_repo_name(cwd))
        for cwd in ("C:/Users/x", "/home/me", "//wsl.localhost/Ubuntu/home", "\\\\wsl$\\Ubuntu"):
            with self.subTest(cwd=cwd):
                self.assertFalse(server._is_network_path(cwd))

    def test_resolve_repo_roots_batches_and_caches(self):
        repo = self.tmp / "repo"
        self._init_repo(repo)
        first = server._resolve_repo_roots([str(repo), str(self.tmp / "nope")])
        self.assertEqual(Path(first[str(repo)]).resolve(), repo.resolve())
        self.assertIs(first[str(self.tmp / "nope")], server.UNRESOLVED)
        # Second call is served from the in-process cache.
        second = server._resolve_repo_roots([str(repo)])
        self.assertEqual(second[str(repo)], first[str(repo)])
        self.assertNotIn(str(self.tmp / "nope"), second)


class RepoFullNameFromUrlTest(unittest.TestCase):
    def test_https_and_ssh_urls(self):
        cases = {
            "https://github.com/acme/widgets.git": "github.com/acme/widgets",
            "https://GitHub.com/acme/widgets": "github.com/acme/widgets",
            "http://gitlab.example.org/acme/widgets.git": "gitlab.example.org/acme/widgets",
            "ssh://git@github.com:22/acme/widgets.git": "github.com/acme/widgets",
            "git@github.com:acme/widgets.git": "github.com/acme/widgets",
            "git@github.com:acme/widgets": "github.com/acme/widgets",
            # GitLab subgroups: every level is part of the repo's identity.
            "https://gitlab.com/orgA/tools/cli.git": "gitlab.com/orgA/tools/cli",
            "https://gitlab.com/orgB/tools/cli.git": "gitlab.com/orgB/tools/cli",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(server._repo_full_name_from_url(url), expected)

    def test_azure_devops_urls(self):
        cases = {
            "https://dev.azure.com/org/projA/_git/app": "dev.azure.com/org/projA/app",
            "https://dev.azure.com/org/projB/_git/app": "dev.azure.com/org/projB/app",
            # Every clone URL of one repository has to give the same name.
            "https://org@dev.azure.com/org/projA/_git/app": "dev.azure.com/org/projA/app",
            "git@ssh.dev.azure.com:v3/org/projA/app": "dev.azure.com/org/projA/app",
            "https://org.visualstudio.com/projA/_git/app": "dev.azure.com/org/projA/app",
            "https://org.visualstudio.com/DefaultCollection/projA/_git/app":
                "dev.azure.com/org/projA/app",
            "org@vs-ssh.visualstudio.com:v3/org/projA/app": "dev.azure.com/org/projA/app",
            # The project's default repository omits the project segment.
            "https://dev.azure.com/org/_git/app": "dev.azure.com/org/app/app",
            "https://dev.azure.com/org/My%20Project/_git/app": "dev.azure.com/org/My Project/app",
            "https://tfs.corp/tfs/Coll/projA/_git/app": "tfs.corp/tfs/Coll/projA/app",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(server._repo_full_name_from_url(url), expected)

    def test_non_hosted_or_incomplete_urls_return_none(self):
        cases = [
            None,
            "",
            "   ",
            "https://github.com/only-a-repo.git",  # no owner segment
            "https://github.com",
            "/home/james/dev/repo",  # plain local path
            "file:///home/james/dev/repo",
        ]
        for url in cases:
            with self.subTest(url=url):
                self.assertIsNone(server._repo_full_name_from_url(url))

    def test_only_unusual_ports_are_part_of_the_name(self):
        for url, expected in (
            ("ssh://git@git.example:2222/org/app.git", "git.example:2222/org/app"),
            ("ssh://git@git.example:2223/org/app.git", "git.example:2223/org/app"),
            ("ssh://git@git.example:22/org/app.git", "git.example/org/app"),
            ("https://git.example:443/org/app", "git.example/org/app"),
            ("https://git.example:8443/org/app", "git.example:8443/org/app"),
            ("https://git.example:99999/org/app", None),
        ):
            with self.subTest(url=url):
                self.assertEqual(server._repo_full_name_from_url(url), expected)


@unittest.skipIf(shutil.which("git") is None, "git not available")
class ResolveRepoNameTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        server._repo_root_cache.clear()
        server._repo_name_cache.clear()

    def _init_repo(self, path: Path, origin: str | None = None) -> None:
        path.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(path)], check=True)
        if origin:
            subprocess.run(
                ["git", "-C", str(path), "remote", "add", "origin", origin],
                check=True,
            )

    def test_repo_with_origin_resolves_full_name(self):
        repo = self.tmp / "repo"
        self._init_repo(repo, "https://github.com/acme/widgets.git")
        self.assertEqual(server._resolve_repo_name(str(repo)), "github.com/acme/widgets")

    def test_repo_without_origin_returns_none(self):
        repo = self.tmp / "repo"
        self._init_repo(repo)
        self.assertIsNone(server._resolve_repo_name(str(repo)))

    def test_nonexistent_root_returns_none(self):
        self.assertIsNone(server._resolve_repo_name(str(self.tmp / "nope")))

    def test_resolve_repo_names_keys_by_cwd_and_caches_by_root(self):
        repo = self.tmp / "repo"
        self._init_repo(repo, "git@github.com:acme/widgets.git")
        sub = repo / "src"
        sub.mkdir()
        roots = {str(repo): str(repo), str(sub): str(repo), str(self.tmp / "plain"): None}
        (self.tmp / "plain").mkdir()
        names = server._resolve_repo_names(roots)
        self.assertEqual(names[str(repo)], "github.com/acme/widgets")
        self.assertEqual(names[str(sub)], "github.com/acme/widgets")
        self.assertIsNone(names[str(self.tmp / "plain")])
        # Second call is served from the per-root cache.
        self.assertEqual(server._resolve_repo_names(roots), names)


class PreferencesTest(unittest.TestCase):
    """Round-trips through the preferences storage, pointed at a throwaway
    settings.json instead of the real one."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self._orig_settings_path = server.SETTINGS_PATH
        server.SETTINGS_PATH = tmp / "settings.json"
        self.addCleanup(setattr, server, "SETTINGS_PATH", self._orig_settings_path)

    def _read(self):
        handler = server.Handler.__new__(server.Handler)
        return handler._read_preferences()

    def _write(self, body):
        # The method only touches module-level SETTINGS_PATH and the body, so
        # an unbound call on an unconstructed handler is safe.
        handler = server.Handler.__new__(server.Handler)
        return handler._write_preferences(body)

    def _stored(self):
        return json.loads(server.SETTINGS_PATH.read_text(encoding="utf-8"))

    def test_group_by_name_round_trips(self):
        self.assertFalse(self._read()["group_repos_by_name"])
        self.assertTrue(self._write({"group_repos_by_name": True})["ok"])
        self.assertTrue(self._stored()["group_repos_by_name"])
        self.assertTrue(self._write({"group_repos_by_name": False})["ok"])
        # An explicit false is a real setting (only None/absent clears a key).
        self.assertFalse(self._stored()["group_repos_by_name"])

    def test_writing_one_preference_leaves_the_other_alone(self):
        self.assertTrue(self._write({"token_usage_retention_days": "30"})["ok"])
        self.assertTrue(self._write({"group_repos_by_name": True})["ok"])
        # The toggle save must not clobber the stored retention.
        self.assertEqual(self._stored()["token_usage_retention_days"], 30)
        self.assertTrue(self._write({"token_usage_retention_days": ""})["ok"])
        self.assertTrue(self._stored()["group_repos_by_name"])

    def test_invalid_retention_rejects_without_touching_settings(self):
        self.assertTrue(self._write({"group_repos_by_name": True})["ok"])
        result = self._write({"token_usage_retention_days": "-5"})
        self.assertFalse(result["ok"])
        self.assertNotIn("token_usage_retention_days", self._stored())

    def test_retention_longer_than_dates_go_back_is_rejected(self):
        self.assertTrue(self._write({"token_usage_retention_days": "36500"})["ok"])
        result = self._write({"token_usage_retention_days": "99999999"})
        self.assertFalse(result["ok"])
        self.assertIn("36500", result["error"])
        self.assertEqual(self._stored()["token_usage_retention_days"], 36500)

    def test_unusable_settings_file_is_reported_and_left_alone(self):
        for content in ('{"hooks": {},}', "[1, 2]", '"text"', "\u00e9".encode("latin-1")):
            with self.subTest(content=content):
                raw = content if isinstance(content, bytes) else content.encode("utf-8")
                server.SETTINGS_PATH.write_bytes(raw)
                result = self._write({"token_usage_retention_days": 30})
                self.assertFalse(result["ok"])
                self.assertIn("settings.json", result["error"])
                self.assertEqual(server.SETTINGS_PATH.read_bytes(), raw)

    def test_settings_file_with_a_byte_order_mark_works(self):
        # Windows PowerShell 5 writes one by default.
        server.SETTINGS_PATH.write_text('{"keep": 1}', encoding="utf-8-sig")
        self.assertTrue(self._write({"token_usage_retention_days": 30})["ok"])
        self.assertEqual(self._stored(), {"keep": 1, "token_usage_retention_days": 30})

    def test_write_is_atomic_and_snapshots_previous_settings(self):
        # Regression: settings.json used to be truncate-then-written, so a
        # crash mid-write lost the whole file (hooks, permissions, ...).
        server.SETTINGS_PATH.write_text('{"keep": true}\n', encoding="utf-8")
        self.assertTrue(self._write({"group_repos_by_name": True})["ok"])
        self.assertTrue(self._stored()["group_repos_by_name"])
        backup = server.SETTINGS_PATH.parent / "settings.json.bak"
        self.assertEqual(json.loads(backup.read_text(encoding="utf-8")), {"keep": True})
        # No temp-file litter left behind.
        leftovers = list(server.SETTINGS_PATH.parent.glob("settings.json.*.tmp"))
        self.assertEqual(leftovers, [])


class RepoRootsEndpointTest(unittest.TestCase):
    def test_directories_that_could_not_be_checked_are_left_out(self):
        answers = {"/repo/src": "/repo", "/plain": None, "/gone": server.UNRESOLVED}
        body = json.dumps({"cwds": list(answers)}).encode("utf-8")
        handler = server.Handler.__new__(server.Handler)
        handler.headers = email.message.Message()
        for key, value in {"Host": "127.0.0.1:9873", "Origin": "http://127.0.0.1:9873",
                           "Content-Length": str(len(body))}.items():
            handler.headers[key] = value
        handler.path = "/api/repo-roots"
        handler.rfile = io.BytesIO(body)
        sent = []
        handler._send_json = lambda obj, status=200: sent.append((status, obj))
        with mock.patch.object(server, "_resolve_repo_roots", return_value=answers), \
                mock.patch.object(server, "_resolve_repo_name", return_value="h/o/repo"):
            handler.do_POST()
        json.dumps(sent[0][1])  # has to be serializable
        self.assertEqual(sent, [(200, {
            "ok": True,
            "roots": {"/repo/src": "/repo", "/plain": None},
            "names": {"/repo/src": "h/o/repo", "/plain": None},
        })])


class RequestProvenanceTest(unittest.TestCase):
    """The loopback API must reject browser-borne cross-site traffic: a Host
    allowlist on everything (DNS-rebinding defense) plus same-origin evidence
    on POSTs and the DB download (CSRF defense)."""

    def _handler(self, headers: dict, path: str = "/shutdown"):
        handler = server.Handler.__new__(server.Handler)
        msg = email.message.Message()
        for key, value in headers.items():
            msg[key] = value
        handler.headers = msg
        handler.path = path
        return handler

    def test_host_allowlist(self):
        for host in ("127.0.0.1:9873", "localhost:9873"):
            with self.subTest(host=host):
                self.assertTrue(self._handler({"Host": host})._host_allowed())
        for host in (None, "evil.example:9873", "127.0.0.1:1", "[::1]:9873"):
            with self.subTest(host=host):
                headers = {} if host is None else {"Host": host}
                self.assertFalse(self._handler(headers)._host_allowed())

    def test_same_origin_evidence(self):
        ok = (
            {"Origin": "http://127.0.0.1:9873"},
            {"Origin": "http://localhost:9873"},
            {"Sec-Fetch-Site": "same-origin"},
        )
        for headers in ok:
            with self.subTest(headers=headers):
                self.assertTrue(self._handler(headers)._same_origin())
        bad = (
            {},
            {"Origin": "http://evil.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "none"},
            {"Host": "127.0.0.1:9873"},  # Host alone is not origin evidence
        )
        for headers in bad:
            with self.subTest(headers=headers):
                self.assertFalse(self._handler(headers)._same_origin())

    def test_do_POST_rejects_foreign_host_and_missing_same_origin(self):
        errors = []

        def record_error(code, *args, **kwargs):
            errors.append(code)

        attacker = self._handler({"Host": "evil.example:9873"})
        attacker.send_error = record_error
        attacker.do_POST()
        self.assertEqual(errors, [403])

        # Right host but no browser same-origin evidence (no Origin header):
        # a no-preflight CSRF POST must not reach the routing dispatch.
        csrf = self._handler({"Host": "127.0.0.1:9873",
                              "Content-Type": "application/json",
                              "Content-Length": "34"})
        csrf.send_error = record_error
        csrf.do_POST()
        self.assertEqual(errors, [403, 403])

    def test_do_GET_blocks_cross_origin_db_download(self):
        errors = []

        def record_error(code, *args, **kwargs):
            errors.append(code)

        rebinded = self._handler({"Host": "evil.example:9873"}, path="/drachometer.db")
        rebinded.send_error = record_error
        rebinded.do_GET()
        self.assertEqual(errors, [403])

        # Right host, but fetched cross-site (DNS rebinding from another page
        # on the same registrable domain): no same-origin evidence -> 403.
        cross_site = self._handler({"Host": "127.0.0.1:9873",
                                    "Sec-Fetch-Site": "cross-site"},
                                   path="/drachometer.db")
        cross_site.send_error = record_error
        cross_site.do_GET()
        self.assertEqual(errors, [403, 403])


if __name__ == "__main__":
    unittest.main()
