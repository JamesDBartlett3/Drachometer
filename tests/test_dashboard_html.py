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
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import drachometer_common as common  # noqa: E402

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


def js(name: str) -> str:
    """Source of one top-level function (or const) of the dashboard page."""
    match = re.search(rf"      (?:(?:async )?function {name}\(.*?\n      \}}|const {name} = .*?;)\n",
                      HTML_SOURCE, re.S)
    assert match, f"{name} not found in drachometer-dashboard.html"
    return match.group(0)


def run_js(test: unittest.TestCase, script: str):
    node = shutil.which("node")
    if not node:
        test.skipTest("node not available")
    result = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8")
    test.assertEqual(result.returncode, 0, result.stderr)
    return json.loads(result.stdout)


class UsageQueryTest(unittest.TestCase):
    """USAGE_SQL merges turns with the hourly totals of purged ones."""

    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        common.ensure_base_schema(self.conn)
        self.sql = re.search(r"const USAGE_SQL = `(.*?)`", HTML_SOURCE, re.S).group(1)

    def _turn(self, machine, session, at, number=1, tokens=10):
        self.conn.execute(
            "INSERT INTO turns (session_id, turn_id, recorded_at, input_tokens, machine_id,"
            " session_start, tool_counts) VALUES (?, ?, ?, ?, ?, ?, '{\"Bash\":1}')",
            (session, f"turn-{number}", at, tokens, machine, number == 1))

    def _usage(self, columns, where="1=1"):
        self.conn.commit()
        self.conn.executescript(self.sql)
        return self.conn.execute(f"SELECT {columns} FROM usage WHERE {where}").fetchall()

    def test_text_stored_in_a_count_column_never_reaches_the_page(self):
        self._turn("m", "s", "2026-01-01T08:00:00+00:00", tokens=HOSTILE)
        self.conn.execute(
            "INSERT INTO usage_hourly VALUES ('m', '2026-01-01T07', '', '', '',"
            " ?, ?, ?, 0, 0, 0, '{}', 0)", ("2" + HOSTILE, "1" + HOSTILE, HOSTILE))
        self.conn.execute("UPDATE turns SET session_start = ?", (HOSTILE,))
        # Run the page's own prepareDb(), collecting the SQL it would execute.
        statements = run_js(self, """const sql = [], DB = {run: (s) => sql.push(s)};
            const ensureDbSchema = () => {}, renderMachinePicker = () => {}, USAGE_SQL = "";
            """ + js("prepareDb") + "prepareDb(); console.log(JSON.stringify(sql.filter(Boolean)));")
        for statement in statements:
            self.conn.execute(statement)
        kinds = self._usage("typeof(turns), typeof(session_starts), typeof(input_tokens)")
        self.assertEqual(kinds, [("integer",) * 3] * 2)

    def test_an_hour_is_read_from_turns_or_totals_never_both(self):
        for hour in ("08", "09"):
            for i in range(3):
                self._turn("a", f"s{hour}{i}", f"2026-01-01T{hour}:0{i}:00.5+00:00")
        common.refresh_hourly_totals(self.conn, "a")
        everything = [(6, 60, 6)]
        columns = "SUM(turns), SUM(input_tokens), SUM(session_starts)"
        self.assertEqual(self._usage(columns), everything)
        self.assertEqual(self._usage("COUNT(*)", "is_total"), [(0,)])
        # Purged in full, then an hour of which only some turns have arrived.
        self.conn.execute("DELETE FROM turns WHERE recorded_at < '2026-01-01T09'")
        self.assertEqual(self._usage(columns), everything)
        self.conn.execute("DELETE FROM turns WHERE session_id = 's091'")
        self.assertEqual(self._usage(columns), everything)
        self.assertEqual(self._usage("recorded_at, tool_counts", "is_total"),
                         [("2026-01-01T08:00:00+00:00", '{"Bash":3}'),
                          ("2026-01-01T09:00:00+00:00", '{"Bash":3}')])

    def test_a_second_model_adds_usage_but_no_turn(self):
        at = "2026-01-01T08:00:00+00:00"
        self._turn("a", "s", at)
        self._turn("a", "s", at, number="1#claude-sonnet-5-6", tokens=500)
        self.conn.execute("UPDATE turns SET model = turn_id")  # two rows in the totals
        common.refresh_hourly_totals(self.conn, "a")
        columns = "SUM(turns), SUM(input_tokens), SUM(session_starts), MAX(is_total)"
        self.assertEqual(self._usage(columns), [(1, 510, 1, 0)])
        self.conn.execute("DELETE FROM turns")
        self.assertEqual(self._usage(columns), [(1, 510, 1, 1)])

    def test_turns_newer_than_the_totals_count(self):
        self._turn("a", "s1", "2026-01-01T08:00:00+00:00")
        common.refresh_hourly_totals(self.conn, "a")
        self._turn("a", "s2", "2026-01-01T08:30:00+00:00")
        self.assertEqual(self._usage("SUM(turns), MAX(is_total)"), [(2, 0)])

    def test_a_total_that_counted_more_tokens_wins_a_tie_on_turns(self):
        self._turn("a", "s", "2026-01-01T08:00:00+00:00", tokens=100)
        common.refresh_hourly_totals(self.conn, "a")
        self.conn.execute("UPDATE turns SET input_tokens = 10")
        self.assertEqual(self._usage("turns, input_tokens, is_total"), [(1, 100, 1)])

    def test_machines_do_not_hide_each_other(self):
        for machine in ("a", "b"):
            self._turn(machine, f"s-{machine}", "2026-01-01T08:00:00+00:00")
            common.refresh_hourly_totals(self.conn, machine)
        self.conn.execute("DELETE FROM turns WHERE machine_id = 'a'")
        self.assertEqual(self._usage("machine_id, turns, is_total", "1=1 ORDER BY machine_id"),
                         [("a", 1, 1), ("b", 1, 0)])

    def test_a_session_spanning_the_purge_counts_once(self):
        self._turn("a", "s", "2026-01-01T08:00:00+00:00", number=1)
        common.refresh_hourly_totals(self.conn, "a")
        self.conn.execute("DELETE FROM turns")
        self._turn("a", "s", "2026-02-01T08:00:00+00:00", number=2)
        self.assertEqual(self._usage("SUM(turns), SUM(session_starts)"), [(2, 1)])


class MachinesAndToolsTest(unittest.TestCase):
    def test_machine_names(self):
        rows = [{"machine_id": "bbbbbbbb1", "name": "laptop"}, {"machine_id": "aaaaaaaa1", "name": "laptop"},
                {"machine_id": "cccccccc1", "name": None}, {"machine_id": "dddddddd1", "name": "desk"}]
        machines = run_js(self, js("machineList") + f"""
            console.log(JSON.stringify(machineList({json.dumps(rows)}, "dddddddd1")));""")
        self.assertEqual([m["name"] for m in machines],
                         ["desk", "laptop (aaaaaaaa)", "laptop (bbbbbbbb)", "machine cccccccc"])
        self.assertEqual([m["isLocal"] for m in machines], [True, False, False, False])

    def test_tool_rows(self):
        turn = {"turns": 1, "is_total": 0, "input_tokens": 10}
        rows = [{**turn, "tool_counts": '{"Bash":2,"Read":1}'}, {**turn, "tool_counts": None},
                {**turn, "tool_counts": "broken"},
                {**turn, "turns": 5, "is_total": 1, "tool_counts": '{"Bash":7}'}]
        tools = run_js(self, "const costOf = () => 1;" + "".join(
            js(n) for n in ("blankAgg", "addTurn", "toolCountsOf", "computeToolRows")) + f"""
            console.log(JSON.stringify(computeToolRows({json.dumps(rows)})));""")
        self.assertEqual([(t["tool_name"], t["n"], t["input_tokens"], t["partial"]) for t in tools],
                         [("Bash", 9, 10, True), ("Read", 1, 10, False)])

    def test_a_second_model_counts_toward_its_turns_tools(self):
        turn = {"session_id": "s", "recorded_at": "t", "is_total": 0}
        rows = [{**turn, "turns": 1, "input_tokens": 10, "tool_counts": '{"Bash":2}'},
                {**turn, "turns": 0, "input_tokens": 5, "tool_counts": "{}"}]
        tools = run_js(self, "const costOf = () => 1;" + "".join(
            js(n) for n in ("blankAgg", "addTurn", "toolCountsOf", "computeToolRows")) + f"""
            console.log(JSON.stringify(computeToolRows({json.dumps(rows)})));""")
        self.assertEqual([(t["n"], t["turns"], t["input_tokens"]) for t in tools], [(2, 1, 15)])

    def test_text_stored_as_a_tool_count_is_dropped(self):
        counts = json.dumps({"Bash": HOSTILE, "Read": 2, "Edit": [1], "Grep": -1})
        entries = run_js(self, js("toolCountsOf") + f"""
            console.log(JSON.stringify(toolCountsOf({{tool_counts: {json.dumps(counts)}}})));""")
        self.assertEqual(entries, [["Read", 2]])

    def _warning(self, needs_update, peers, newest="0.0.7"):
        warning = {"this_machine": {"name": "desk", "version": "0.0.6", "needs_update": needs_update},
                   "newest_version": newest, "peers": peers}
        return run_js(self, js("versionWarningText") + f"""
            console.log(JSON.stringify(versionWarningText({json.dumps(warning)})));""")

    def test_version_warning_names_what_to_update(self):
        laptop = {"reason": "version", "name": "laptop", "version": "0.0.5", "needs_update": True}
        silent = {"reason": "version", "name": None, "address": "10.0.0.9:9874", "version": None,
                  "needs_update": True}
        server = {"reason": "version", "name": "server", "version": "0.0.7", "needs_update": False}
        text = self._warning(False, [laptop, silent], newest="0.0.6")
        self.assertIn("Not syncing with laptop, 10.0.0.9:9874:", text)
        self.assertIn("Update needed on laptop (v0.0.5), 10.0.0.9:9874 (version unknown).", text)
        self.assertNotIn("this machine", text)
        text = self._warning(True, [laptop, server])
        self.assertIn("Update needed on this machine (v0.0.6), laptop (v0.0.5).", text)
        self.assertIn("newest version in this mesh is v0.0.7", text)

    def test_warning_about_a_clone(self):
        text = self._warning(False, [{"reason": "same_machine_id", "name": "vm2"}])
        self.assertIn("new-machine-id", text)
        self.assertNotIn("Update needed", text)

    def test_no_warning(self):
        self.assertEqual(run_js(self, js("versionWarningText") + """
            console.log(JSON.stringify(versionWarningText(null)));"""), "")

    def test_warning_about_an_unreachable_machine(self):
        def text(problem):
            return run_js(self, js("listenProblemText") + f"""
                console.log(JSON.stringify(listenProblemText({json.dumps(problem)})));""")

        self.assertIn("listen on 10.0.0.5", text({"reason": "address_gone", "host": "10.0.0.5", "port": 1}))
        self.assertIn("port 9874 is in use", text({"reason": "port_in_use", "host": "0.0.0.0", "port": 9874}))
        self.assertEqual(text(None), "")

    def test_text_in_a_number_column_is_not_shown(self):
        shown = run_js(self, js("fmt") + f"""
            console.log(JSON.stringify([{json.dumps(HOSTILE)}, null, undefined, 0, 1500, "7"].map(fmt)));""")
        self.assertEqual(shown, ["0", "0", "0", "0", "1.5K", "7"])

    def test_names_from_other_machines_are_escaped(self):
        for field in ("s.machine", "t.machine", "m.name", "m.id"):
            self.assertIn(f"${{esc({field})}}", HTML_SOURCE)
        self.assertNotRegex(HTML_SOURCE, r"\$\{(s\.machine|t\.machine|m\.name)\}")


class ThemeTest(unittest.TestCase):
    """Loads themes from a stand-in that answers the way tweakcn.com does:
    ".json" addresses exist for built-in themes only, and anything unknown
    gets a 500."""

    COMMUNITY = "cmoj88c0h000404ld36zu87j8"

    def _load(self, *links: str, keep: bool = False) -> list:
        return run_js(self, f"""
            let applied = {{}}, asked;
            const document = {{ documentElement: {{ style: {{
              setProperty: (k, v) => (applied[k] = v), removeProperty: (k) => delete applied[k] }} }} }};
            const fetch = async (url) => {{
              asked.push(url);
              const ok = ["{self.COMMUNITY}", "claude", "claude.json"]
                .includes(url.replace("https://tweakcn.com/r/themes/", ""));
              return {{ ok, status: ok ? 200 : 500, json: async () => ({{
                name: "Wild Party ",
                cssVars: {{ light: {{ primary: "white", radius: "2rem" }},
                           dark: {{ primary: "oklch(0.6 0.2 321)", radius: "0rem",
                                    ...(url.includes("claude") ? {{ accent: "cyan" }} : {{}}) }} }} }}) }};
            }};
            let customThemeActive = false, themeLoadedFor = null, themeLoadedName = null;
            {js("THEME_VAR_MAP")}{js("parseTweakcnInput")}{js("loadTweakcnTheme")}
            (async () => {{
              const results = [];
              for (const link of {json.dumps(links)}) {{
                asked = [];
                if (!{json.dumps(keep)}) [applied, customThemeActive] = [{{}}, false];
                const r = await loadTweakcnTheme(link).then((name) => ({{ name }}), (e) => ({{ error: e.message }}));
                results.push({{ link, ...r, applied: {{ ...applied }}, asked, customThemeActive }});
              }}
              console.log(JSON.stringify(results));
            }})();""")

    def test_every_kind_of_theme_link_loads(self):
        for result in self._load(
                f"https://tweakcn.com/themes/{self.COMMUNITY}",
                f"https://tweakcn.com/editor/theme/{self.COMMUNITY}",
                f"https://tweakcn.com/r/themes/{self.COMMUNITY}",
                f"  {self.COMMUNITY} ",
                "https://tweakcn.com/editor/theme?theme=claude",
                "https://tweakcn.com/editor/theme?tab=colors&theme=claude#top",
                "https://tweakcn.com/r/themes/claude.json",
                "claude"):
            with self.subTest(result["link"]):
                self.assertEqual(result.get("name"), "Wild Party", result)
                accents = {"--accent2": "cyan", "--range": "cyan"} if "claude" in result["link"] else {}
                # The radius comes from the light palette, as on tweakcn.
                self.assertEqual(result["applied"],
                                 {"--accent": "oklch(0.6 0.2 321)", "--radius": "2rem", **accents})

    def test_nothing_is_left_of_the_previous_theme(self):
        _, second = self._load("claude", self.COMMUNITY, keep=True)
        self.assertEqual(second["applied"], {"--accent": "oklch(0.6 0.2 321)", "--radius": "2rem"})

    def test_unknown_theme_is_explained_and_changes_nothing(self):
        [result] = self._load("https://tweakcn.com/themes/no-such-theme")
        self.assertIn('could not load the theme "no-such-theme" (HTTP 500)', result["error"])
        self.assertEqual((result["applied"], result["customThemeActive"]), ({}, False))

    def test_other_links_are_not_requested(self):
        for result in self._load("", "https://example.com/themes/claude", "https://tweakcn.com/editor/theme"):
            with self.subTest(result["link"]):
                self.assertIn("doesn't look like a tweakcn theme link", result["error"])
                self.assertEqual(result["asked"], [])


class MarkdownTest(unittest.TestCase):
    """The README window and the release notes."""

    def _html(self, *texts: str) -> list:
        functions = "".join(js(name) for name in (
            "esc", "renderMarkdown", "markdownTable", "codeBox", "headingSlug", "inline"))
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "texts.json"  # the README is too long for a command line
            source.write_text(json.dumps(texts), encoding="utf-8")
            return run_js(self, f"""{functions}
                const texts = JSON.parse(require("fs").readFileSync({json.dumps(str(source))}, "utf-8"));
                console.log(JSON.stringify(texts.map((text) => renderMarkdown(text))));""")

    def test_table(self):
        [html] = self._html(
            "Before:\n\n| Name | Count | |\n| :--- | ----: |:-:|\n| `a\\|<b>` | **2** | x |\n| only |\n\nAfter")
        self.assertEqual(html, (
            '<p>Before:</p><div class="table-box"><table><thead><tr><th style="text-align:left">Name</th>'
            '<th style="text-align:right">Count</th><th style="text-align:center"></th></tr></thead><tbody>'
            '<tr><td style="text-align:left"><code>a|&lt;b&gt;</code></td>'
            '<td style="text-align:right"><strong>2</strong></td><td style="text-align:center">x</td></tr>'
            '<tr><td style="text-align:left">only</td><td style="text-align:right"></td>'
            '<td style="text-align:center"></td></tr></tbody></table></div><p>After</p>'))

    def test_code_boxes_have_copy_buttons_also_within_lists(self):
        [html] = self._html("1. Delete it:\n   ```bash\n   # all\n\n     rm <x>\n   ```\n2. Done\n")
        self.assertRegex(html, (
            r'^<ol><li>Delete it:<div class="code-box"><pre><code># all\n\n  rm &lt;x&gt;</code></pre>'
            r'<button[^>]*class="copy-btn"[^>]*>Copy</button></div></li><li>Done</li></ol>$'))

    def test_nested_lists(self):
        self.assertEqual(self._html("1. One\n   - a\n   - b\n     more\n2. Two\n\ntext", "3. x\n- y"), [
            "<ol><li>One<ul><li>a</li><li>b\nmore</li></ul></li><li>Two</li></ol><p>text</p>",
            '<ol start="3"><li>x</li></ol><ul><li>y</li></ul>'])

    def test_text_formats(self):
        texts = ["`<mesh-id> **x**`", "**[`f_a_b`](f.json)** _(not set)_ *your* A_B_C 2 * 3 * 4",
                 "[up](#a-b)", "see https://e.org/a_b_c.", "a \\* b &amp; c & d", "> q\n> **r**"]
        new_tab = 'target="_blank" rel="noopener noreferrer"'
        self.assertEqual(self._html(*texts), [
            "<p><code>&lt;mesh-id&gt; **x**</code></p>",
            f'<p><strong><a href="f.json" {new_tab}><code>f_a_b</code></a></strong> '
            "<em>(not set)</em> <em>your</em> A_B_C 2 * 3 * 4</p>",
            '<p><a href="#a-b">up</a></p>',
            f'<p>see <a href="https://e.org/a_b_c" {new_tab}>https://e.org/a_b_c</a>.</p>',
            "<p>a * b &amp; c &amp; d</p>",
            "<blockquote><p>q\n<strong>r</strong></p></blockquote>"])

    def test_hostile_release_notes_are_harmless(self):
        for html in self._html(HOSTILE, f"| {HOSTILE} |\n| --- | --- |", f"- `{HOSTILE}`\n# {HOSTILE}",
                               "[x](javascript:alert(1)) ![y](javascript:alert) [z](data:text/html,x)",
                               '[a](https://e.org/"onclick="x) ![b" onerror="x](c.png)'):
            with self.subTest(html):
                found = []
                parser = HTMLParser()
                parser.handle_starttag = lambda tag, attrs: found.append((tag, dict(attrs)))
                parser.feed(html)
                self.assertTrue(found)
                for tag, attrs in found:
                    self.assertNotEqual(tag, "script")
                    self.assertFalse([name for name in attrs if name.startswith("on")])
                    self.assertNotRegex(attrs.get("href", "") + attrs.get("src", ""), "script:|data:")

    def test_the_readme(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        [html] = self._html(text)
        fences = len(re.findall(r"^ *```", text, re.M)) // 2
        self.assertEqual((html.count("<pre>"), html.count('class="copy-btn"')), (fences, fences))
        self.assertEqual(html.count("<table>"), len(re.findall(r"^\| *-", text, re.M)))
        prose = re.sub(r"<(pre|code)>.*?</\1>", "", html, flags=re.S)
        for leftover in ("```", "**", "](", "|"):
            self.assertNotIn(leftover, prose)
        targets = set(re.findall(r'href="#([^"]*)"', html))
        self.assertTrue(targets)
        self.assertLessEqual(targets, set(re.findall(r'id="readme-([^"]*)"', html)))


class ChartStartPositionsTest(unittest.TestCase):
    """Charts animate from what they show now. Here 10 pixels are one label
    wide, and one unit of value is one pixel up from 100."""

    def _starts(self, old: dict, labels: list, datasets: list, **config) -> list:
        return run_js(self, f"""
            const old = {json.dumps(old)};
            const along = (i) => 10 * i, across = (v) => 100 - v;
            const flipped = {json.dumps(config.get("indexAxis"))} === "y";
            const point = (i, v) => flipped ? {{ y: along(i), x: across(v), base: 100 }}
                                            : {{ x: along(i), y: across(v), base: 100 }};
            const scales = [along, across].map((getPixelForValue) => ({{ getPixelForValue }}));
            const chart = {{
              data: old, scales: flipped ? {{ y: scales[0], x: scales[1] }} : {{ x: scales[0], y: scales[1] }},
              getDatasetMeta: (d) => ({{ data: old.datasets[d].data.map((v, i) => point(i, v)) }}) }};
            {js("startPositions")}
            console.log(JSON.stringify(startPositions(chart, {{
              type: {json.dumps(config.get("type", "line"))},
              options: {{ indexAxis: {json.dumps(config.get("indexAxis"))} }},
              data: {{ labels: {json.dumps(labels)}, datasets: {json.dumps(datasets)} }} }})));""")

    def _line(self, labels: str, values: list, old_labels: str, old_values: list) -> list:
        [starts] = self._starts(
            {"labels": list(old_labels), "datasets": [{"label": "Opus", "data": old_values}]},
            list(labels), [{"label": "Opus", "data": values}])
        return [(p["x"], 100 - p["y"]) for p in starts] if starts else starts

    def test_changed_values_start_from_the_previous_ones(self):
        self.assertEqual(self._line("abc", [1, 9, 3], "abc", [1, 2, 3]), [(0, 1), (10, 2), (20, 3)])

    def test_shorter_and_longer_ranges_zoom(self):
        self.assertEqual(self._line("cd", [3, 4], "abcd", [1, 2, 3, 4]), [(20, 3), (30, 4)])
        # What comes into view starts beyond the edge, with its own value.
        self.assertEqual(self._line("abcde", [1, 2, 3, 4, 5], "cd", [3, 4]),
                         [(-20, 1), (-10, 2), (0, 3), (10, 4), (20, 5)])
        self.assertEqual(self._line("abc", [1, 2, 3], "ac", [1, 3]), [(0, 1), (5, 2), (10, 3)])

    def test_nothing_in_common(self):
        old = {"labels": ["Mon"], "datasets": [{"label": "Opus", "data": [1]}]}
        self.assertIsNone(self._starts(old, ["13:00"], [{"label": "Opus", "data": [1]}]))
        self.assertIsNone(self._starts(old, [], []))

    def test_new_line_starts_at_zero(self):
        old = {"labels": ["a", "b"], "datasets": [{"label": "Opus", "data": [5, 6]}]}
        haiku, opus = self._starts(old, ["a", "b"], [
            {"label": "Haiku", "data": [1, 2]}, {"label": "Opus", "data": [7, 8]}])
        self.assertEqual([(p["x"], p["y"]) for p in haiku], [(0, 100), (10, 100)])
        self.assertEqual([(p["x"], p["y"]) for p in opus], [(0, 95), (10, 94)])

    def test_bars_follow_their_tool_to_another_rank(self):
        [starts] = self._starts({"labels": ["Bash", "Read"], "datasets": [{"data": [9, 8]}]},
                                ["Read", "Bash", "Edit"], [{"data": [10, 9, 1]}], type="bar", indexAxis="y")
        self.assertEqual(starts, [{"x": 92, "y": 10, "base": 100}, {"x": 91, "y": 0, "base": 100},
                                  {"x": 100, "base": 100}])


class FolderRowsTest(unittest.TestCase):
    """Runs the page's folder tree under node."""

    def _rows(self, *cwds: str, collapsed: tuple = ()) -> list:
        functions = "".join(js(name) for name in (
            "esc", "blankAgg", "addTurn", "normPath", "treeToggle", "buildFolderTree",
            "commonFolder", "folderTreeToRows", "folderNameCell"))
        return run_js(self, f"""
            const costOf = () => 1, sortState = {{}};
            const applySorts = (rows) => rows.sort((a, b) => (a.name < b.name ? -1 : 1));
            const expandState = {{ collapsedFolders: new Set({json.dumps(collapsed)}) }};
            {functions}
            const tree = buildFolderTree({json.dumps(cwds)}.map((cwd) => ({{ cwd }})));
            console.log(JSON.stringify(folderTreeToRows(tree).map((f) => {{
              const text = folderNameCell(f).replace("</sup>", " | ").replace(/<[^>]*>/g, "");
              return "  ".repeat(f.level) + text + " " + f.turns;
            }})));""")

    def test_everything_below_the_common_folder_is_open(self):
        cwds = ("C:\\work\\me\\app", "C:\\work\\me\\app\\src\\deep\\er", "C:\\work\\me\\lib")
        self.assertEqual(self._rows(*cwds), [
            "C: &gt; work | ▼me 3", "  ▼app 2", "    ▼src 1", "      ▼deep 1", "        er 1", "  lib 1"])
        self.assertEqual(self._rows(*cwds, collapsed=("C:/work/me/app",)), [
            "C: &gt; work | ▼me 3", "  ▶app 2", "  lib 1"])

    def test_a_folder_with_usage_of_its_own_is_never_folded_away(self):
        self.assertEqual(self._rows("/home/me", "/home/me/app/src"), [
            "/home | ▼me 2", "  ▼app 1", "    src 1"])

    def test_each_drive_has_its_own_common_folder(self):
        self.assertEqual(self._rows("C:/a/b", "c:\\a\\b", "D:/", "/srv/x/one", "/srv/x/two"), [
            "D: 1", "C: &gt; a | b 2", "/srv | ▼x 2", "  one 1", "  two 1"])

    def test_folder_names_are_escaped(self):
        rows = run_js(self, "".join(map(js, ("esc", "treeToggle", "folderNameCell"))) + f"""
            const f = {{ name: {json.dumps(HOSTILE)}, parents: [{json.dumps(HOSTILE)}],
                         path: {json.dumps(HOSTILE)}, children: new Map(), level: 0 }};
            console.log(JSON.stringify(folderNameCell(f) + folderNameCell(f, true)));""")
        self.assertIn("folder-repo", rows)
        self.assertNotIn("<img", rows)
        self.assertNotIn("<script", rows)


@unittest.skipIf(shutil.which("node") is None, "node not available")
class RepositoryRowsTest(unittest.TestCase):
    """Runs the page's repository grouping under node against a fake server.
    Usage may only be hidden when the server confirmed it is not a repo."""

    def _rows(self, answers: dict, by_name: bool = False, branch: str = "main",
              later: dict | None = None) -> dict:
        start = HTML_SOURCE.index("function normPath(p)")
        end = HTML_SOURCE.index("function renderRepoTable()")
        script = f"""
const costOf = () => 1;
let now = 1e12;
Date.now = () => now;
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
  if ({json.dumps(later)}) {{
    Object.assign(answers, {json.dumps(later)});
    now += 60 * 1000;
    await refreshRepoRoots(cwds); // too early to ask again
    now += 5 * 60 * 1000;
    await refreshRepoRoots(cwds);
  }}
  const rows = computeRepoRows(cwds.map((cwd) => ({{ cwd, git_branch: {json.dumps(branch)} }})));
  console.log(JSON.stringify({{
    requests, folders: [...repoKeysByFolder(cwds.map((cwd) => ({{ cwd, git_branch: {json.dumps(branch)} }})))].sort(),
    branches: rows.map((r) => r.branchList.map((b) => [b.name, b.turns])), rows: rows.map((r) => [r.key, r.name, r.turns]).sort(),
    owners: groupByOwner(rows).map((o) => [o.key, o.name, o.turns, o._cost, o.repos.map((r) => r.name)]),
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

    def test_nested_deleted_folders_reach_the_repo(self):
        rows = self._rows({
            "/repo": ["/repo", None], "/repo/src": None, "/repo/src/deep": None,
            "/far/app": None, "/far/app/src": None, "/far/app/src/deep": None,
        })["rows"]
        self.assertEqual(rows, [["/far/app", "app", 3], ["/repo", "repo", 3]])

    def test_which_folders_lead_to_a_repository(self):
        # /app was only used below its root; /gone cannot be checked here.
        answers = {"/app/src": ["/app", "host/me/app"], "/clone": ["/clone", "host/me/app"],
                   "/notes": [None, None], "/gone": None}
        self.assertEqual(self._rows(answers)["folders"], [
            ["/app", "/app"], ["/clone", "/clone"], ["/gone", "/gone"]])
        self.assertEqual(self._rows(answers, by_name=True)["folders"][:2],
                         [["/app", "host/me/app"], ["/clone", "host/me/app"]])
        # Without a branch, nothing says that /gone was a repository.
        self.assertNotIn(["/gone", "/gone"], self._rows(answers, branch="")["folders"])

    def test_branch_named_like_a_javascript_method(self):
        for branch in ("constructor", "toString", "__proto__"):
            with self.subTest(branch=branch):
                result = self._rows({"/repo": ["/repo", None]}, branch=branch)
                self.assertEqual(result["branches"], [[[branch, 1]]])

    def test_only_missing_answers_are_asked_for_again(self):
        result = self._rows(
            {"/done": ["/done", "host/me/done"], "/new": [None, None], "/no-origin": ["/no-origin", None],
             "/unmounted": None}, by_name=True,
            later={"/new": ["/new", None], "/no-origin": ["/no-origin", "host/me/named"]})
        self.assertEqual(result["requests"], [4, 3])
        self.assertEqual(sorted(name for _, name, _ in result["rows"]),
                         ["done", "named", "new", "unmounted"])

    def test_more_directories_than_one_request_allows(self):
        answers = {f"/r/{i:03}": [f"/r/{i:03}", None] for i in range(620)}
        result = self._rows(answers)
        self.assertEqual(result["requests"], [500, 120])
        self.assertEqual(len(result["rows"]), 620)

    def test_same_named_repos_in_different_projects_stay_separate(self):
        result = self._rows({
            "/a/app": ["/a/app", "dev.azure.com/org/projA/app"],
            "/a/clone": ["/a/clone", "dev.azure.com/org/projA/app"],
            "/b/app": ["/b/app", "dev.azure.com/org/projB/app"],
        }, by_name=True)
        self.assertEqual(result["rows"], [
            ["dev.azure.com/org/projA/app", "app", 2],
            ["dev.azure.com/org/projB/app", "app", 1],
        ])
        self.assertEqual(result["owners"], [
            ["dev.azure.com/org/projA", "org/projA", 2, 2, ["app"]],
            ["dev.azure.com/org/projB", "org/projB", 1, 1, ["app"]],
        ])

    def test_repositories_are_grouped_under_their_owner(self):
        self.assertEqual(self._rows({
            "/a": ["/a", "github.com/me/one"],
            "/a/src": ["/a", "github.com/me/one"],
            "/b": ["/b", "github.com/me/two"],
            "/c": ["/c", "git.local/me/three"],  # same name on another server
            "/d": ["/d", "git.local/bare"],
            "/e": ["/e", None],
            "/gone": None,
        }, by_name=True)["owners"], [
            ["github.com/me", "me", 3, 3, ["one", "two"]],
            ["git.local/me", "me", 1, 1, ["three"]],
            ["git.local", "git.local", 1, 1, ["bare"]],
            ["", "(unknown owner)", 2, 2, ["e", "gone"]],
        ])


if __name__ == "__main__":
    unittest.main()
