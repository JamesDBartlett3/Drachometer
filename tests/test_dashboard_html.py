#!/usr/bin/env python3
"""Regression tests for the dashboard's HTML escaping (stored-XSS hardening).

session_id and stop_reason are DB columns a mesh peer (or a foreign
drag-and-drop database) can fill with any string, so both interpolations
must go through esc() -- rendered markup executes at the dashboard's origin,
where it could read /drachometer.db and drive the loopback control API.

Run with:  python -m unittest discover -s tests
"""

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HTML_SOURCE = (ROOT / "drachometer-dashboard.html").read_text(encoding="utf-8")

HOSTILE = '<img src=x onerror="alert(1)"><script>alert(2)</script>'


class EscapingCallSitesTest(unittest.TestCase):
    """The tripwire: session_id/stop_reason must not reach innerHTML raw."""

    def test_session_table_escapes_session_id(self):
        self.assertIn("${esc(s.session_id.slice(0, 12))}", HTML_SOURCE)
        self.assertNotIn("${s.session_id.slice", HTML_SOURCE)

    def test_turns_table_escapes_stop_reason(self):
        self.assertIn("${esc(t.stop_reason)}", HTML_SOURCE)
        self.assertNotIn("${t.stop_reason", HTML_SOURCE)


class EscBehaviorTest(unittest.TestCase):
    """Runs the page's actual esc() under node and confirms it neutralizes
    hostile DB values. Skipped where node is unavailable."""

    def _esc_source(self) -> str:
        match = re.search(r"function esc\(s\) \{.*?\n      \}", HTML_SOURCE, re.S)
        self.assertIsNotNone(match, "esc() not found in drachometer-dashboard.html")
        return match.group(0)

    def test_hostile_session_id_and_stop_reason_render_escaped(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = (
            self._esc_source()
            + f"""
const hostile = {HOSTILE!r};
const sessionCell = `<td class="mono">${{esc(hostile.slice(0, 12))}}...</td>`;
const stopCell = `<td>${{esc(hostile)}}</td>`;
for (const rendered of [sessionCell, stopCell]) {{
    if (/[<>]/.test(rendered.replace(/<(\\/?)td[^>]*>|\\.\\.\\./g, ""))) {{
        console.error(rendered);
        process.exit(1);
    }}
    if (rendered.includes("<img") || rendered.includes("<script")) {{
        console.error(rendered);
        process.exit(1);
    }}
}}
console.log("ok");
"""
        )
        result = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, f"hostile value rendered unescaped:\n{result.stderr}")
        self.assertIn("ok", result.stdout)

    def test_numbers_are_accepted(self):
        # Preferences pass the retention window as a JSON number; esc() used
        # to throw on it and leave the modal stuck on "Loading...".
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        script = self._esc_source() + "\nconsole.log(JSON.stringify([esc(30), esc(null), esc('')]));"
        result = subprocess.run([node, "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), ["30", "", ""])


@unittest.skipIf(shutil.which("node") is None, "node not available")
class RepositoryRowsTest(unittest.TestCase):
    """Runs the page's repository grouping under node against a fake server.
    Usage may only be hidden when the server confirmed it is not a repo."""

    def _rows(self, answers: dict, by_name: bool = False) -> dict:
        start = HTML_SOURCE.index("function normPath(p)")
        end = HTML_SOURCE.index("function renderRepoTable()")
        script = f"""
const costOf = () => 1;
const answers = {json.dumps(answers)};  // cwd -> [root, name]; absent: unknown
const requests = [];
globalThis.fetch = async (url, options) => {{
  const cwds = JSON.parse(options.body).cwds;
  requests.push(cwds.length);
  const roots = {{}}, names = {{}};
  for (const c of cwds.slice(0, 500)) {{
    if (!answers[c]) continue;
    [roots[c], names[c]] = answers[c];
  }}
  return {{ ok: true, json: async () => ({{ ok: true, roots, names }}) }};
}};
{HTML_SOURCE[start:end]}
(async () => {{
  const cwds = Object.keys(answers);
  allCwdSet = new Set(cwds);
  repoGroupByName = {json.dumps(by_name)};
  await refreshRepoRoots(cwds);
  const rows = computeRepoRows(cwds.map((cwd) => ({{ cwd, git_branch: "main" }})));
  console.log(JSON.stringify({{
    requests, rows: rows.map((r) => [r.key, r.name, r.turns]).sort(),
  }}));
}})();
"""
        result = subprocess.run([shutil.which("node"), "-"], input=script,
                                capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_only_confirmed_non_repos_are_hidden(self):
        rows = self._rows({
            "/work/app/src": ["/work/app", None],
            "/work/notes": [None, None],
            "/other-machine/proj": None,
        })["rows"]
        self.assertEqual(rows, [["/other-machine/proj", "proj", 1], ["/work/app", "app", 1]])

    def test_deleted_folder_rolls_up_into_a_repo_but_not_into_a_non_repo(self):
        rows = self._rows({
            "/home/me": [None, None],
            "/home/me/gone": None,
            "/home/me/app": ["/home/me/app", None],
            "/home/me/app/old-dir": None,
        })["rows"]
        self.assertEqual(rows, [["/home/me/app", "app", 2], ["/home/me/gone", "gone", 1]])

    def test_more_directories_than_one_request_allows(self):
        answers = {f"/r/{i:03}": [f"/r/{i:03}", None] for i in range(620)}
        result = self._rows(answers)
        self.assertEqual(result["requests"], [500, 120])
        self.assertEqual(len(result["rows"]), 620)

    def test_same_named_repos_in_different_projects_stay_separate(self):
        rows = self._rows({
            "/a/app": ["/a/app", "dev.azure.com/org/projA/app"],
            "/a/clone": ["/a/clone", "dev.azure.com/org/projA/app"],
            "/b/app": ["/b/app", "dev.azure.com/org/projB/app"],
        }, by_name=True)["rows"]
        self.assertEqual(rows, [
            ["dev.azure.com/org/projA/app", "org/projA/app", 2],
            ["dev.azure.com/org/projB/app", "org/projB/app", 1],
        ])


if __name__ == "__main__":
    unittest.main()
