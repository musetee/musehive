"""Tests for scripts/project_status.py and its thin seam in hive.py / index.html."""
import contextlib
from datetime import date
import fcntl
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parent
SCRIPT = REPO / "scripts" / "project_status.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import hive
import project_status as ps
import test_hive

TODAY = date(2026, 12, 4)
SPEC = "acme/overview#42"
ISSUE_URL = "https://example.invalid/acme/overview/issues/42"
NO_CONFIG = {"XDG_CONFIG_HOME": "/nonexistent", "MUSEHIVE_PROJECTS_ISSUE": "",
             "MUSEHIVE_PROJECTS_CONFIG": ""}
VIEW = ["issue", "view", "42", "--repo", "acme/overview",
        "--json", "body,url,state,title"]


class FakeGh:
    """In-memory gh stub recording reads and body edits."""

    def __init__(self, body="", state="OPEN", fail=None):
        self.issue = {"body": body, "url": ISSUE_URL, "state": state,
                      "title": "Project Status"}
        self.fail = tuple(fail) if fail else None
        self.calls, self.writes = [], []

    def __call__(self, argv, stdin=None):
        self.calls.append((list(argv), stdin))
        if self.fail and tuple(argv[:len(self.fail)]) == self.fail:
            raise ps.ProjectStatusError("gh exit 1: boom")
        if argv[:2] == ["issue", "view"]:
            return json.dumps(self.issue)
        if argv[:2] == ["issue", "edit"]:
            self.writes.append((list(argv), stdin))
            self.issue["body"] = stdin
            return ""
        raise AssertionError(f"unexpected gh call: {argv}")


def cli(argv, gh=None, env=NO_CONFIG, today=TODAY):
    out, err = io.StringIO(), io.StringIO()
    code = ps.main(argv, run=gh or FakeGh(), env=env, today=today, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


class ParseAndRenderTest(unittest.TestCase):
    def test_parses_emojis_keywords_dates_and_links(self):
        body = "\n".join([
            "# Project overview",
            "",
            "- 🟢 **Atlas Recon** [2026-12-04] Batch 04 converged — [打开](https://example.invalid/pr/1)",
            "- [review] **Drift / Eval** [2026-12-03] Ready for sign-off — [PR #19](https://example.invalid/pr/19)",
            "- 🔴 **Patch Synth** Waiting on split decision — https://example.invalid/i/7",
            "- ✅ **Pulse Lite** [2026-12-01]: Shipped v1.2",
            "- ⚪ **Legacy Tool** — On hold",
            "- 🟢 **Bad Link** [2026-12-04] Keeps summary — [x](javascript:alert(1))",
            "- 🟢 **Atlas Recon** [2026-12-01] Duplicate slug ignored",
            "",
            "Hand-written note below.",
        ])
        parsed = ps.parse_body(body)
        self.assertEqual(parsed.header, ("# Project overview",))
        self.assertEqual(parsed.other, ("Hand-written note below.",))
        self.assertEqual([(p.id, p.name, p.state, p.updated_at, p.url) for p in parsed.projects], [
            ("atlas-recon", "Atlas Recon", "active", "2026-12-04", "https://example.invalid/pr/1"),
            ("drift-eval", "Drift / Eval", "review", "2026-12-03", "https://example.invalid/pr/19"),
            ("patch-synth", "Patch Synth", "blocked", "", "https://example.invalid/i/7"),
            ("pulse-lite", "Pulse Lite", "done", "2026-12-01", None),
            ("legacy-tool", "Legacy Tool", "paused", "", None),
            ("bad-link", "Bad Link", "active", "2026-12-04", None),
        ])
        self.assertEqual(parsed.projects[0].summary, "Batch 04 converged")
        self.assertEqual(parsed.projects[2].summary, "Waiting on split decision")
        self.assertEqual(parsed.projects[3].summary, "Shipped v1.2")
        self.assertEqual(parsed.projects[4].summary, "On hold")

        rendered = ps.render_body(parsed)
        self.assertEqual(ps.render_body(ps.parse_body(rendered)), rendered, "round-trip idempotent")

    def test_upsert_preserves_order_casing_state_and_url_when_omitted(self):
        parsed = ps.parse_body(
            "- 🟡 **Alpha Core** [2026-12-01] Old alpha — [打开](https://example.invalid/a)\n"
            "- 🟢 **Beta Lab** [2026-12-02] Old beta\n"
        )
        updated = ps.upsert_project(parsed, "alpha-core", "New alpha result", TODAY)
        self.assertEqual([p.id for p in updated.projects], ["alpha-core", "beta-lab"],
                         "updating an existing project must keep its position")
        p0 = updated.projects[0]
        self.assertEqual((p0.name, p0.state, p0.summary, p0.updated_at, p0.url),
                         ("Alpha Core", "review", "New alpha result", "2026-12-04",
                          "https://example.invalid/a"))

        cleared = ps.upsert_project(updated, "alpha-core", "Fresh run", TODAY,
                                    state="active", clear_url=True)
        self.assertEqual((cleared.projects[0].state, cleared.projects[0].url),
                         ("active", None))

        appended = ps.upsert_project(cleared, "Gamma Ops", "Just started", TODAY,
                                     url="https://example.invalid/g")
        self.assertEqual([p.id for p in appended.projects],
                         ["alpha-core", "beta-lab", "gamma-ops"])
        self.assertEqual(appended.projects[2].state, "active")

    def test_upsert_and_remove_validation(self):
        parsed = ps.parse_body(
            "- 🟢 **Alpha** [2026-12-01] One\n"
            "- 🟢 **Beta** [2026-12-01] Two\n"
        )
        with self.assertRaises(ps.ProjectStatusError):
            ps.upsert_project(parsed, "alpha", "x", TODAY, state="bogus")
        with self.assertRaises(ps.ProjectStatusError):
            ps.upsert_project(parsed, "alpha", "x", TODAY, url="javascript:alert(1)")
        with self.assertRaises(ps.ProjectStatusError):
            ps.upsert_project(parsed, "alpha", "x", TODAY,
                              url="https://user:secret@example.invalid/r")
        with self.assertRaises(ps.ProjectStatusError):
            ps.upsert_project(parsed, "alpha", "x", TODAY, name="Beta")
        with self.assertRaises(ps.ProjectStatusError):
            ps.upsert_project(parsed, "alpha", "x", TODAY, url="https://example.invalid/1",
                              clear_url=True)
        with self.assertRaises(ps.ProjectStatusError):
            ps.remove_project(parsed, "missing")
        removed = ps.remove_project(parsed, "alpha")
        self.assertEqual([p.id for p in removed.projects], ["beta"])

    def test_ambiguous_duplicate_slugs_refuse_writes(self):
        ambiguous = ps.parse_body(
            "- 🟢 **A/B** [2026-12-01] First\n"
            "- 🟢 **A B** [2026-12-02] Second\n"
            "- 🟢 **Gamma** [2026-12-02] Third\n"
        )
        self.assertEqual(ambiguous.duplicates, (("a-b", "A/B", "A B"),))
        # Read-only list still succeeds uniquely, while any write refuses to drop rows
        self.assertEqual([p["id"] for p in ps.hive_projects(ambiguous)], ["a-b", "gamma"])
        with self.assertRaises(ps.ProjectStatusError) as ctx:
            ps.upsert_project(ambiguous, "gamma", "Updated", TODAY)
        self.assertIn("A/B", str(ctx.exception))
        self.assertIn("A B", str(ctx.exception))
        with self.assertRaises(ps.ProjectStatusError):
            ps.remove_project(ambiguous, "gamma")

    def test_untouched_long_row_is_preserved_verbatim(self):
        long_line = "- 🟢 **Alpha** " + ("x" * 210) + "TAIL — [PR](https://example.invalid/pr/1)"
        body = long_line + "\n- 🟢 **Beta** old\n"
        updated = ps.upsert_project(ps.parse_body(body), "Beta", "new", TODAY)
        rendered = ps.render_body(updated)
        self.assertIn(long_line, rendered.splitlines(),
                      "untouched hand-edited row must not be truncated or reformatted")
        self.assertIn("- 🟢 **Beta** [2026-12-04] new", rendered.splitlines())

    def test_credentialed_urls_are_rejected_everywhere(self):
        cred = "https://user:pass@example.invalid/report"
        self.assertIsNone(ps.clean_url(cred))
        self.assertIsNone(hive.http_url(cred))
        parsed = ps.parse_body(f"- 🟢 **Alpha** [2026-12-04] Summary — [打开]({cred})\n")
        self.assertIsNone(parsed.projects[0].url)
        cleaned = hive.clean_project({"name": "Alpha", "summary": "Summary", "url": cred})
        self.assertIsNone(cleaned["url"])


class ConfigTest(unittest.TestCase):
    def test_precedence_and_malformed_does_not_fall_through(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "swarm-hive" / "projects"
            cfg.parent.mkdir(parents=True)
            cfg.write_text("# comment\n\nacme/from-file#9\n", encoding="utf-8")
            env = {"XDG_CONFIG_HOME": td}
            self.assertEqual(ps.resolve_spec(None, env), "acme/from-file#9")
            self.assertEqual(ps.resolve_spec(None, {**env, "MUSEHIVE_PROJECTS_ISSUE": "acme/env#5"}),
                             "acme/env#5")
            self.assertEqual(ps.resolve_spec("acme/flag#1", {**env, "MUSEHIVE_PROJECTS_ISSUE": "acme/env#5"}),
                             "acme/flag#1")
            self.assertIsNone(ps.resolve_spec("not-a-spec", env))
            self.assertIsNone(ps.resolve_spec(None, {**env, "MUSEHIVE_PROJECTS_ISSUE": "bad"}))


class CliTest(unittest.TestCase):
    def test_demo_is_offline_and_valid(self):
        gh = FakeGh(fail=["issue", "view"])
        code, out, err = cli(["list", "--hive-json", "--demo"], gh)
        self.assertEqual((code, err, gh.calls), (0, "", []))
        data = json.loads(out)
        self.assertEqual((data["status"], data["source"]), ("ok", "demo"))
        self.assertGreaterEqual(len(data["projects"]), 3)
        self.assertTrue(all(p["url"].startswith("https://example.invalid/")
                            for p in data["projects"]))

    def test_unconfigured_hive_json_is_clean_unavailable(self):
        gh = FakeGh()
        code, out, err = cli(["list", "--hive-json"], gh)
        self.assertEqual((code, err, gh.calls), (0, "", []))
        data = json.loads(out)
        self.assertEqual((data["status"], data["configured"], data["projects"]),
                         ("unavailable", False, []))

    def test_list_reads_open_issue_and_clears_closed_issue(self):
        body = "- 🟡 **Atlas** [2026-12-04] Ready for review — [打开](https://example.invalid/pr/1)\n"
        code, out, _ = cli(["list", "--issue", SPEC, "--hive-json"], FakeGh(body))
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual((data["status"], data["source"], data["issue_url"]),
                         ("ok", "issue", ISSUE_URL))
        self.assertEqual(len(data["projects"]), 1)
        self.assertEqual(data["projects"][0]["state"], "review")

        code2, out2, _ = cli(["list", "--issue", SPEC, "--hive-json"], FakeGh(body, state="CLOSED"))
        self.assertEqual(code2, 0)
        d2 = json.loads(out2)
        self.assertEqual((d2["status"], d2["projects"], d2["issue_url"]), ("ok", [], None))

    def test_gh_error_exits_nonzero(self):
        code, out, _ = cli(["list", "--issue", SPEC, "--hive-json"],
                           FakeGh(fail=["issue", "view"]))
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["status"], "error")

    def test_set_and_rm_write_under_lock(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / "ps.lock"
            env = {**NO_CONFIG, "MUSEHIVE_PROJECTS_LOCK": str(lock)}
            gh = FakeGh("")
            code, out, err = cli(["set", "--issue", SPEC, "--state", "review",
                                  "--url", "https://example.invalid/pr/9",
                                  "Atlas Recon", "Stage report ready"], gh, env=env)
            self.assertEqual((code, err), (0, ""))
            self.assertIn("updated", out)
            self.assertIn("- 🟡 **Atlas Recon** [2026-12-04] Stage report ready — [打开](https://example.invalid/pr/9)",
                          gh.issue["body"])

            # Idempotent re-run writes nothing
            writes_before = len(gh.writes)
            code2, out2, _ = cli(["set", "--issue", SPEC, "atlas-recon", "Stage report ready"],
                                 gh, env=env)
            self.assertEqual((code2, len(gh.writes)), (0, writes_before))
            self.assertIn("no change", out2)

            # Remove writes empty marker
            code3, out3, _ = cli(["rm", "--issue", SPEC, "atlas-recon"], gh, env=env)
            self.assertEqual(code3, 0)
            self.assertEqual(gh.issue["body"].strip(), ps.EMPTY_LINE)

    def test_closed_issue_refuses_writes(self):
        with tempfile.TemporaryDirectory() as td:
            env = {**NO_CONFIG, "MUSEHIVE_PROJECTS_LOCK": str(Path(td) / "ps.lock")}
            gh = FakeGh("", state="CLOSED")
            code, _, err = cli(["set", "--issue", SPEC, "Atlas", "Summary"], gh, env=env)
            self.assertEqual((code, gh.writes), (2, []))
            self.assertIn("not open", err)


class SubtrackGuardTest(unittest.TestCase):
    """Optional tracks.tsv: a registered sub-track may not open its own overview row."""
    TRACKS = ("slug\tdomain\trepos\tstatus\tnote\n"
              "alpha\talpha\tr\tactive\t\n"
              "alpha-track1\talpha\tr\tactive\t\n"
              "beta-lab\tbeta\tr\tactive\t\n"
              "beta-old\tbeta\tr\tarchived\t\n")
    BODY = ("- 🟢 **Alpha & Partners** [2026-12-01] Domain row\n"
            "- 🟢 **Alpha Track1** [2026-12-01] Legacy split row\n")

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        td = Path(self._td.name)
        self.tracks = td / "tracks.tsv"
        self.tracks.write_text(self.TRACKS, encoding="utf-8")
        self.env = {**NO_CONFIG, "MUSEHIVE_PROJECTS_LOCK": str(td / "ps.lock"),
                    "MUSEHIVE_TRACKS_FILE": str(self.tracks)}

    def set_(self, gh, *args, env=None):
        return cli(["set", "--issue", SPEC, *args], gh, env=env or self.env)

    def test_subtrack_new_row_refused_with_domain_hint(self):
        gh = FakeGh("- 🟢 **Alpha & Partners** [2026-12-01] Domain row\n")
        code, _, err = self.set_(gh, "alpha-track1", "Sub result")
        self.assertEqual((code, gh.writes), (2, []))
        self.assertIn("sub-track of domain 'alpha'", err)
        self.assertIn("e.g. 'Alpha & Partners'", err)
        self.assertIn("--allow-subtrack", err)
        code, _, err = self.set_(FakeGh(""), "--tracks-file", str(self.tracks), "beta-lab", "x")
        self.assertEqual(code, 2)
        self.assertIn("update the 'beta' domain row", err)

    def test_allowed_cases(self):
        gh = FakeGh(self.BODY)
        self.assertEqual(self.set_(gh, "alpha", "Domain update")[0], 0)            # pid == domain
        self.assertEqual(self.set_(gh, "Alpha Track1", "Existing row")[0], 0)     # row already exists
        self.assertEqual(self.set_(gh, "beta-lab", "Opt in", "--allow-subtrack")[0], 0)
        self.assertEqual(self.set_(gh, "beta-old", "Archived track")[0], 0)        # archived: not guarded
        self.assertEqual(self.set_(gh, "gamma-ops", "Unregistered")[0], 0)
        ids = [p.id for p in ps.parse_body(gh.issue["body"]).projects]
        self.assertEqual(ids, ["alpha-partners", "alpha-track1", "alpha", "beta-lab", "beta-old", "gamma-ops"])

    def test_no_registry_degrades_cleanly(self):
        missing = {**self.env, "MUSEHIVE_TRACKS_FILE": str(self.tracks.with_name("none.tsv"))}
        self.assertEqual(self.set_(FakeGh(""), "alpha-track1", "x", env=missing)[0], 0)
        self.assertEqual(self.set_(FakeGh(""), "--tracks-file", "", "alpha-track1", "x")[0], 0)
        self.assertIsNone(ps.check_not_subtrack(ps.parse_body(""), "alpha-track1", None))


class HiveSeamTest(unittest.TestCase):
    def collect(self, payload, script=SCRIPT):
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            return json.dumps(payload)
        return hive.collect_projects({"projects_script": script, "run": run}), calls

    def test_projects_are_allowlisted_and_scrubbed(self):
        raw = {
            "status": "ok",
            "configured": True,
            "source": "issue",
            "issue_url": ISSUE_URL,
            "projects": [
                {"id": "atlas", "name": "Atlas", "state": "review",
                 "summary": "Check /home/somebody/report.pdf",
                 "updated_at": "2026-12-04", "url": "https://example.invalid/pr/1",
                 "extra": "drop-me"},
                {"id": "home-alice-project", "name": "/home/alice/Project", "state": "bogus",
                 "summary": "Keep summary", "url": "javascript:alert(1)"},
                {"id": "empty", "name": "Empty", "summary": ""},
                "junk",
            ],
        }
        out, calls = self.collect(raw)
        self.assertEqual(calls, [[sys.executable, str(SCRIPT), "list", "--hive-json"]])
        self.assertEqual((out["status"], out["source"], out["issue_url"]),
                         ("ok", "issue", ISSUE_URL))
        self.assertEqual(len(out["projects"]), 2)
        p0, p1 = out["projects"]
        self.assertEqual((p0["id"], p0["state"], p0["summary"], p0["url"]),
                         ("atlas", "review", "Check ~/report.pdf", "https://example.invalid/pr/1"))
        self.assertNotIn("extra", p0)
        self.assertEqual((p1["name"], p1["id"], p1["state"], p1["url"]),
                         ("~/Project", "project", "active", None))
        self.assertNotIn("alice", p1["id"])

    def test_unavailable_paths_never_raise(self):
        idle = {"status": "unavailable", "configured": False, "projects": []}
        self.assertEqual(self.collect({"status": "unavailable", "projects": []})[0], idle)
        self.assertEqual(self.collect(["junk"])[0], idle)
        for script in (None, "", REPO / "scripts" / "no_such_project_status.py"):
            out, calls = self.collect({"status": "ok", "projects": []}, script)
            self.assertEqual((out, calls), (idle, []))
        self.assertEqual(hive.collect_projects({}), idle)

    def test_registered_in_live_and_demo(self):
        self.assertEqual(hive.default_ctx(env={})["projects_script"], SCRIPT)
        live = hive.live_cache()
        self.addCleanup(live.close)
        src = live.sources["projects"]
        self.assertIs(src.fn, hive.collect_projects)
        self.assertEqual((src.ttl, src.pool), (hive.BOARD_TTL, "slow"))
        demo = hive.live_cache(demo=True)
        self.addCleanup(demo.close)
        self.assertIn("projects", demo.sources)
        self.assertIs(demo.sources["projects"].fn, hive._demo_projects)

    def test_cache_handles_error_and_stale(self):
        calls = [0]

        def flaky(ctx):
            calls[0] += 1
            if calls[0] == 1:
                return {"status": "ok", "configured": True, "source": "issue",
                        "issue_url": ISSUE_URL,
                        "projects": [{"id": "a", "name": "Alpha", "state": "active",
                                      "summary": "Up", "updated_at": "2026-12-04", "url": None}]}
            raise RuntimeError("gh failed")

        cache = hive.HiveCache({"projects": {"fn": flaky, "ttl": 0, "pool": "fast"}},
                               force_interval=0)
        self.addCleanup(cache.close)
        d1 = cache.get()
        self.assertEqual(d1["projects"]["status"], "ok")
        self.assertFalse(d1["projects"].get("stale"))
        d2 = cache.get(force=True)
        # Wait briefly for forced refresh future to finish
        cache.sources["projects"].fut.result(timeout=5)
        d3 = cache.get()
        self.assertEqual(d3["projects"]["status"], "ok")
        self.assertTrue(d3["projects"].get("stale"))

        def always_fail(ctx):
            raise RuntimeError("boom /secret/path")

        c2 = hive.HiveCache({"projects": {"fn": always_fail, "ttl": 60, "pool": "fast"}})
        self.addCleanup(c2.close)
        de = c2.get()
        self.assertEqual(de["projects"]["status"], "error")
        self.assertNotIn("/secret/path", de["projects"]["reason"])


PROJECT_UI_CHECKS = r"""
const walk = (n, f) => {
  if (n && typeof n === 'object') { f(n); (n.children || []).forEach(c => walk(c, f)); }
};
const links = root => {
  const out = [];
  walk(root, n => { if (typeof n.href === 'string') out.push(n.href); });
  return out;
};
const panel = api.projectsPanel();

// Both unavailable -> panel stays hidden
api.renderProjects({
  projects: { status: 'unavailable', configured: false, projects: [] },
  todo: { status: 'unavailable', configured: false, count: 0, url: null },
});
assert.strictEqual(panel.hidden, true);

// Projects + Boss to-do link in EN and ZH
const sample = {
  projects: {
    status: 'ok', configured: true, source: 'issue',
    issue_url: 'https://example.invalid/overview/1',
    projects: [
      { id: 'alpha', name: 'Alpha', state: 'active', summary: 'Converged +1.2 dB',
        updated_at: '2026-12-04', url: 'https://example.invalid/pr/1' },
      { id: 'beta', name: 'Beta', state: 'review', summary: 'Needs merge review',
        updated_at: '2026-12-03', url: 'javascript:alert(1)' },
    ],
  },
  todo: { status: 'ok', configured: true, count: 5, url: 'https://example.invalid/todo/183' },
};
assert.strictEqual(api.getLang(), 'en');
api.renderProjects(sample);
assert.strictEqual(panel.hidden, false);
assert.match(panel.textContent, /Project status/);
assert.match(panel.textContent, /Alpha/);
assert.match(panel.textContent, /Converged \+1\.2 dB/);
assert.match(panel.textContent, /Boss to-do \(5\) ↗/);
assert.deepStrictEqual(links(panel), [
  'https://example.invalid/overview/1',
  'https://example.invalid/todo/183',
  'https://example.invalid/pr/1',
], 'only http(s) URLs become links; javascript: URL on Beta is dropped');

api.setLang('zh');
api.renderProjects(sample);
assert.match(panel.textContent, /项目状态/);
assert.match(panel.textContent, /推进中/);
assert.match(panel.textContent, /待拍板/);
assert.match(panel.textContent, /老板待办 \(5\) ↗/);
assert.match(panel.textContent, /编辑状态 ↗/);

// Todo-only mode (projects unavailable, todo URL configured)
api.renderProjects({
  projects: { status: 'unavailable', configured: false, projects: [] },
  todo: { status: 'ok', configured: true, count: 0, url: 'https://example.invalid/todo/183' },
});
assert.strictEqual(panel.hidden, false);
assert.match(panel.textContent, /老板待办 ↗/);
assert.deepStrictEqual(links(panel), ['https://example.invalid/todo/183']);

// Non-http todo URL is ignored -> hidden when projects also unavailable
api.renderProjects({
  projects: { status: 'unavailable', configured: false, projects: [] },
  todo: { status: 'ok', configured: true, count: 2, url: 'javascript:alert(1)' },
});
assert.strictEqual(panel.hidden, true);
assert.deepStrictEqual(links(panel), []);

// Focus on a project named 'todo' must stay on the project link when boss to-do appears
const todoProj = {
  status: 'ok', configured: true, source: 'issue',
  issue_url: 'https://example.invalid/overview/1',
  projects: [
    { id: 'todo', name: 'Todo App', state: 'active', summary: 'Shipping',
      updated_at: '2026-12-04', url: 'https://example.invalid/p/todo' },
  ],
};
api.renderProjects({ projects: todoProj, todo: { status: 'unavailable', configured: false, count: 0, url: null } });
const projLink = [];
walk(panel, n => { if (n.href === 'https://example.invalid/p/todo') projLink.push(n); });
assert.strictEqual(projLink.length, 1);
projLink[0].focus();
api.renderProjects({ projects: todoProj, todo: { status: 'ok', configured: true, count: 3, url: 'https://example.invalid/todo/183' } });
assert.strictEqual(document.activeElement.href, 'https://example.invalid/p/todo',
  'focus must stay on project named todo when boss to-do link appears');

console.log('project status ui checks passed');
"""


@unittest.skipUnless(shutil.which("node"), "node needed for the DOM-stub harness")
class ProjectStatusUiTest(unittest.TestCase):
    def test_project_status_panel_and_todo_link(self):
        stubs, marker, _ = test_hive.HIVE_UI_HARNESS.partition("const calm")
        self.assertTrue(marker, "the DOM stubs in test_hive.py moved")
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(stubs + PROJECT_UI_CHECKS, encoding="utf-8")
            out = subprocess.run(["node", str(harness), str(REPO / "index.html")],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("project status ui checks passed", out.stdout)


if __name__ == "__main__":
    unittest.main()
