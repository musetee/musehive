"""Offline tests for scripts/hive_up.py (no network, no cmd.exe)."""
import contextlib, functools, importlib.util, io, json, tempfile, threading, unittest
from unittest import mock
from pathlib import Path

import hive, wizard

spec = importlib.util.spec_from_file_location("hive_up", Path(__file__).parent / "scripts" / "hive_up.py")
hu = importlib.util.module_from_spec(spec); spec.loader.exec_module(hu)

STATUS_2222 = "tcp://host.tail1.ts.net:2222 (tailnet only)\n|-- tcp://127.0.0.1:2222\n"
STATUS_8766 = ("https://host.tail1.ts.net:8766 (tailnet only)\n|-- / proxy http://127.0.0.1:8766\n")
STATUS_MULTI = ("https://host.tail1.ts.net (tailnet only)\n|-- / proxy http://127.0.0.1:3000\n\n" + STATUS_8766)


def fake_proc(root, pid, ppid, start, argv, comm="x"):
    d = Path(root) / str(pid); d.mkdir()
    (d / "stat").write_text(f"{pid} ({comm} x) S {ppid} 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 0 {start} 0 0\n")
    (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    (d / "comm").write_text(comm)


class Queen(unittest.TestCase):
    def test_find_and_write(self):
        with tempfile.TemporaryDirectory() as t:
            fake_proc(t, 100, 1, 111, ["bash"], "bash")
            fake_proc(t, 200, 100, 4242, ["node", "/usr/lib/claude"], "node")
            fake_proc(t, 300, 200, 5, ["python3", "x.py"], "python3")
            self.assertEqual(hu.find_ancestor_queen(300, t), 200)
            self.assertIsNone(hu.find_ancestor_queen(100, t))
            qf = Path(t) / "out" / "queen.json"
            qf.parent.mkdir()
            qf.write_text(json.dumps({"pid": 200, "model": "M1"}))
            st, claim = hu.write_queen_claim(qf, 200, None, proc=t)
            data = json.loads(qf.read_text())
            self.assertEqual((st, data["pid_starttime"], data["client"], data["model"]), ("written", 4242, "claude", "M1"))
            self.assertIn("reported_at", data)

    def test_claim_crowns_local_proc_bee(self):
        with tempfile.TemporaryDirectory() as t:
            fake_proc(t, 200, 1, 4242, ["node", "/usr/lib/claude"], "node")
            qf = Path(t) / "queen.json"
            self.assertEqual(hu.write_queen_claim(qf, 200, "M1", proc=t)[0], "written")
            claim = hive.read_queen_claim({"queen_file": str(qf)})
            self.assertIsInstance(claim["pid_starttime"], int)
            bee = {"source": "local_proc", "pid": 200, "role": "worker"}
            hive.apply_queen_claim([bee], claim, proc_dir=t)
            self.assertEqual(bee["role"], "coordinator")
            self.assertEqual(bee["role_label"], "蜂后")

    def test_not_found_keeps_file(self):
        with tempfile.TemporaryDirectory() as t:
            qf = Path(t) / "q.json"
            self.assertEqual(hu.write_queen_claim(qf, None, proc=t)[0], "not_found")
            qf.write_text('{"pid": 7}')
            self.assertEqual(hu.write_queen_claim(qf, 999, proc=t)[0], "unchanged")
            self.assertEqual(json.loads(qf.read_text()), {"pid": 7})


class PaneAnchor(unittest.TestCase):
    PANE = {"HERDR_PANE_ID": "pane-7", "HERDR_TAB_ID": "tab-2"}

    def crown(self, t, env):
        fake_proc(t, 100, 1, 111, ["bash"], "bash")
        fake_proc(t, 200, 100, 4242, ["node", "/usr/lib/claude"], "node")
        fake_proc(t, 300, 200, 5, ["python3", "x.py"], "python3")
        qf = Path(t) / "queen.json"
        hu.write_queen_claim(qf, 200, "M1", proc=t, env=env)
        return qf

    def test_write_records_pane_and_tab(self):
        with tempfile.TemporaryDirectory() as t:
            data = json.loads(self.crown(t, self.PANE).read_text())
            self.assertEqual((data["herdr_pane"], data["herdr_tab"]), ("pane-7", "tab-2"))
            for k in ("pid", "pid_starttime", "client", "model", "name", "reported_at"):
                self.assertIn(k, data)

    def test_write_without_herdr_stores_none(self):
        with tempfile.TemporaryDirectory() as t:
            data = json.loads(self.crown(t, {"HERDR_PANE_ID": "  "}).read_text())
            self.assertEqual((data["herdr_pane"], data["herdr_tab"]), (None, None))

    def test_pane_match_survives_pid_change(self):
        with tempfile.TemporaryDirectory() as t:
            qf = self.crown(t, self.PANE)
            fake_proc(t, 900, 1, 9999, ["node", "/usr/lib/claude"], "node")   # restarted queen
            fake_proc(t, 901, 900, 1, ["python3", "y.py"], "python3")
            ok, reason, claim = hu.is_current_queen(qf, env={"HERDR_PANE_ID": "pane-7"}, start_pid=901, proc=t)
            self.assertTrue(ok, reason)
            self.assertIn("herdr_pane", reason)
            self.assertEqual(claim["pid"], 200)

    def test_other_pane_holds_crown(self):
        with tempfile.TemporaryDirectory() as t:
            qf = self.crown(t, self.PANE)
            # even with matching pid, a different pane id means another pane wears the crown
            ok, reason, _ = hu.is_current_queen(qf, env={"HERDR_PANE_ID": "pane-8"}, start_pid=300, proc=t)
            self.assertFalse(ok)
            self.assertIn("another pane", reason)

    def test_pid_fallback_legacy_claim(self):
        with tempfile.TemporaryDirectory() as t:
            fake_proc(t, 200, 1, 4242, ["node", "/usr/lib/claude"], "node")
            fake_proc(t, 300, 200, 5, ["python3", "x.py"], "python3")
            qf = Path(t) / "queen.json"
            qf.write_text(json.dumps({"pid": 200, "pid_starttime": 4242}))          # PID-only legacy claim
            self.assertTrue(hu.is_current_queen(qf, env={}, start_pid=300, proc=t)[0])
            self.assertTrue(hu.is_current_queen(qf, env={"HERDR_PANE_ID": "p"}, start_pid=300, proc=t)[0])
            qf.write_text(json.dumps({"pid": 200, "pid_starttime": 1}))             # PID reused
            ok, reason, _ = hu.is_current_queen(qf, env={}, start_pid=300, proc=t)
            self.assertFalse(ok)
            self.assertIn("reused", reason)
            qf.write_text(json.dumps({"pid": 201, "pid_starttime": 4242}))
            self.assertFalse(hu.is_current_queen(qf, env={}, start_pid=300, proc=t)[0])

    def test_no_claim(self):
        with tempfile.TemporaryDirectory() as t:
            self.assertEqual(hu.is_current_queen(Path(t) / "none.json", env={})[::2], (False, None))

    def run_whoami(self, qf, env, *extra):
        buf = io.StringIO()
        with mock.patch.dict(hu.os.environ, env, clear=True), contextlib.redirect_stdout(buf):
            rc = hu.main(["--whoami", "--queen-file", str(qf),
                          "--subqueens-file", str(Path(qf).parent / "subqueens.json"), *extra])
        return rc, buf.getvalue()

    def test_whoami_cli_read_only(self):
        with tempfile.TemporaryDirectory() as t:
            qf = self.crown(t, self.PANE)
            before = qf.read_bytes()
            with mock.patch.object(hu, "ensure_server", side_effect=AssertionError("must not start")):
                rc, out = self.run_whoami(qf, {"HERDR_PANE_ID": "pane-7"}, "--json")
                self.assertEqual(rc, 0)
                self.assertTrue(json.loads(out)["queen"])
                rc, out = self.run_whoami(qf, {"HERDR_PANE_ID": "pane-8"})
                self.assertEqual(rc, 1)
                self.assertIn("another pane", out)
            self.assertEqual(qf.read_bytes(), before)

    def test_hive_crowns_bee_by_pane_after_restart(self):
        with tempfile.TemporaryDirectory() as t:
            qf = self.crown(t, {"HERDR_PANE_ID": "w1:p1"})
            claim = hive.read_queen_claim({"queen_file": str(qf)})
            gone = {"source": "local_proc", "pid": 555, "role": "worker"}
            pane_bee = {"source": "fleet", "pane": "w1:p1"}
            other = {"source": "fleet", "pane": "w1:p2"}
            hive.apply_queen_claim([gone, other, pane_bee], claim, proc_dir=t)
            self.assertEqual(pane_bee.get("role"), "coordinator")
            self.assertNotIn("role", other)
            self.assertEqual(gone["role"], "worker")

    def test_hive_pid_match_still_wins(self):
        with tempfile.TemporaryDirectory() as t:
            qf = self.crown(t, {"HERDR_PANE_ID": "w1:p1"})
            claim = hive.read_queen_claim({"queen_file": str(qf)})
            proc_bee = {"source": "local_proc", "pid": 200}
            pane_bee = {"source": "fleet", "pane": "w1:p1"}
            hive.apply_queen_claim([proc_bee, pane_bee], claim, proc_dir=t)
            self.assertEqual(proc_bee.get("role"), "coordinator")
            self.assertNotIn("role", pane_bee)


class SubQueen(unittest.TestCase):
    """分蜂后: per-pane badges in subqueens.json; queen.json is never written."""

    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.t = t = self._t.name
        fake_proc(t, 100, 1, 111, ["bash"], "bash")
        fake_proc(t, 200, 100, 4242, ["node", "/usr/lib/claude"], "node")     # main queen
        fake_proc(t, 300, 200, 5, ["python3", "x.py"], "python3")
        fake_proc(t, 400, 100, 7777, ["codex"], "codex")                      # sub-queen A
        fake_proc(t, 401, 400, 6, ["python3", "x.py"], "python3")
        fake_proc(t, 500, 100, 8888, ["node", "/usr/lib/claude"], "node")     # sub-queen B
        fake_proc(t, 501, 500, 7, ["python3", "x.py"], "python3")
        self.qf = Path(t) / "queen.json"
        self.sqf = Path(t) / "subqueens.json"
        hu.write_queen_claim(self.qf, 200, "M0", proc=t, env={"HERDR_PANE_ID": "w1:p0"})
        self.queen_bytes = self.qf.read_bytes()

    def tearDown(self):
        self.assertEqual(self.qf.read_bytes(), self.queen_bytes, "queen.json must never change")
        self._t.cleanup()

    def claim(self, project, pid, pane=None, **kw):
        env = {"HERDR_PANE_ID": pane, "HERDR_TAB_ID": "tab-1"} if pane else {}
        return hu.write_subqueen_claim(self.sqf, project, pid, proc=self.t, env=env, **kw)

    def entries(self):
        return json.loads(self.sqf.read_text())

    def cli(self, env, *args):
        buf = io.StringIO()
        q = functools.partial(hu.is_current_queen, proc=self.t)
        s = functools.partial(hu.is_current_subqueen, proc=self.t)
        r = functools.partial(hu.retire_subqueen_claim, proc=self.t)
        w = functools.partial(hu.write_subqueen_claim, proc=self.t)
        with mock.patch.dict(hu.os.environ, env, clear=True), contextlib.redirect_stdout(buf), \
                mock.patch.object(hu, "is_current_queen", q), mock.patch.object(hu, "is_current_subqueen", s), \
                mock.patch.object(hu, "retire_subqueen_claim", r), mock.patch.object(hu, "write_subqueen_claim", w), \
                mock.patch.object(hu, "ensure_server", side_effect=AssertionError("must not start")):
            rc = hu.main(["--queen-file", str(self.qf), "--subqueens-file", str(self.sqf), *args])
        return rc, buf.getvalue()

    def test_default_file_env(self):
        with mock.patch.dict(hu.os.environ, {"MUSEHIVE_SUBQUEENS_FILE": "/x/s.json"}):
            self.assertEqual(hu.default_subqueens_file(), Path("/x/s.json"))
        with mock.patch.dict(hu.os.environ, {"XDG_STATE_HOME": "/st"}, clear=True):
            self.assertEqual(hu.default_subqueens_file(), Path("/st/muse-swarm/subqueens.json"))

    def test_multiple_panes_claim_without_touching_queen(self):
        self.assertEqual(self.claim("alpha", 400, "w1:p1", model="gpt")[0], "written")
        st, c = self.claim("beta", 500, "w1:p2", name="分蜂后 · B")
        self.assertEqual(st, "written")
        e = self.entries()
        self.assertEqual(set(e), {"w1:p1", "w1:p2"})
        a = e["w1:p1"]
        self.assertEqual((a["project"], a["name"], a["pid"], a["pid_starttime"], a["client"], a["model"],
                          a["herdr_pane"], a["herdr_tab"]),
                         ("alpha", "分蜂后 · alpha", 400, 7777, "codex", "gpt", "w1:p1", "tab-1"))
        self.assertIn("reported_at", a)
        self.assertEqual((c["name"], c["client"]), ("分蜂后 · B", "claude"))
        self.claim("alpha2", 400, "w1:p1")                    # re-claim updates in place, keeps model
        e = self.entries()
        self.assertEqual((len(e), e["w1:p1"]["project"], e["w1:p1"]["model"]), (2, "alpha2", "gpt"))

    def test_pid_key_and_not_found(self):
        self.assertEqual(self.claim("x", None), ("not_found", None))
        self.assertEqual(self.claim("x", 999), ("not_found", None))
        self.assertFalse(self.sqf.exists())
        self.assertEqual(self.claim("gamma", 400)[0], "written")
        self.assertEqual(list(self.entries()), ["pid:400"])

    def test_stale_pid_entries_pruned_on_write(self):
        self.sqf.write_text(json.dumps({
            "pid:999": {"pid": 999, "pid_starttime": 1},          # dead
            "pid:400": {"pid": 400, "pid_starttime": 1},          # pid reused (starttime differs)
            "pid:500": {"pid": 500, "pid_starttime": 8888},       # alive
            "w9:p9": {"pid": 999, "herdr_pane": "w9:p9"},          # pane entries are never pruned
        }))
        self.claim("alpha", 400, "w1:p1")
        self.assertEqual(set(self.entries()), {"pid:500", "w9:p9", "w1:p1"})

    def test_is_current_subqueen_pane_and_pid(self):
        self.claim("alpha", 400, "w1:p1")
        self.claim("gamma", 500)                               # no Herdr: pid key
        ok, reason, c = hu.is_current_subqueen(self.sqf, env={"HERDR_PANE_ID": "w1:p1"}, start_pid=501, proc=self.t)
        self.assertTrue(ok and "herdr_pane" in reason and c["project"] == "alpha")   # pane survives pid change
        ok, reason, c = hu.is_current_subqueen(self.sqf, env={}, start_pid=501, proc=self.t)
        self.assertTrue(ok and "pid" in reason and c["project"] == "gamma")
        self.assertFalse(hu.is_current_subqueen(self.sqf, env={}, start_pid=300, proc=self.t)[0])
        self.assertFalse(hu.is_current_subqueen(self.sqf, env={"HERDR_PANE_ID": "w1:p7"}, start_pid=300,
                                                proc=self.t)[0])
        self.assertFalse(hu.is_current_subqueen(Path(self.t) / "none.json", env={}, proc=self.t)[0])

    def test_whoami_queen_subqueen_none(self):
        self.claim("alpha", 400, "w1:p1")
        self.claim("gamma", 500)
        cases = [({"HERDR_PANE_ID": "w1:p0"}, "300", 0, "queen", True, False, None),
                 ({"HERDR_PANE_ID": "w1:p1"}, "401", 0, "subqueen", False, True, "alpha"),
                 ({}, "501", 0, "subqueen", False, True, "gamma"),
                 ({"HERDR_PANE_ID": "w1:p7"}, "100", 1, "none", False, False, None)]
        for env, pid, rc, role, queen, sub, project in cases:
            got, out = self.cli(env, "--whoami", "--json", "--queen-pid", pid)
            d = json.loads(out)
            self.assertEqual((got, d["role"], d["queen"], d["subqueen"], d["project"]),
                             (rc, role, queen, sub, project), out)
            for k in ("reason", "claim_pid", "claim_herdr_pane", "herdr_pane"):
                self.assertIn(k, d)
        self.assertEqual(self.cli({"HERDR_PANE_ID": "w1:p0"}, "--whoami")[1].split(":")[0], "是蜂后(总蜂后)")
        self.assertEqual(self.cli({"HERDR_PANE_ID": "w1:p1"}, "--whoami")[1].split(":")[0], "是分蜂后(alpha)")
        self.assertTrue(self.cli({"HERDR_PANE_ID": "w1:p7"}, "--whoami", "--queen-pid", "100")[1]
                        .startswith("不是蜂后"))

    def test_cli_claim_and_retire_only_own_entry(self):
        rc, out = self.cli({"HERDR_PANE_ID": "w1:p1"}, "--subqueen", "alpha", "--queen-pid", "400",
                           "--model", "gpt", "--json")
        self.assertEqual((rc, json.loads(out)["subqueen"]), (0, "written"))
        rc, out = self.cli({"HERDR_PANE_ID": "w1:p2"}, "--subqueen", "beta", "--queen-pid", "500")
        self.assertEqual(rc, 0)
        self.assertIn("分蜂后 · beta", out)
        self.assertEqual(self.entries()["w1:p1"]["model"], "gpt")
        rc, out = self.cli({"HERDR_PANE_ID": "w1:p1"}, "--retire-subqueen", "--queen-pid", "401", "--json")
        d = json.loads(out)
        self.assertEqual((rc, d["subqueen"], d["claim"]["project"]), (0, "retired", "alpha"))
        self.assertEqual(list(self.entries()), ["w1:p2"])
        rc, _ = self.cli({"HERDR_PANE_ID": "w1:p1"}, "--retire-subqueen", "--queen-pid", "401")
        self.assertEqual(rc, 1)
        self.assertEqual(list(self.entries()), ["w1:p2"])

    def test_subqueen_checked_against_tracks_registry(self):
        tracks = Path(self.t) / "tracks.tsv"
        tracks.write_text("slug\tdomain\trepos\tstatus\tnote\n# c\nalpha-track1\talpha\tr\tactive\t\n"
                          "beta-lab\tbeta\tr\tactive\t\ngamma-old\tgamma\t\tarchived\t\n")
        base = ("--queen-pid", "400", "--json")
        rc, out = self.cli({"HERDR_PANE_ID": "w1:p1"}, "--subqueen", "alpha-track1", "--tracks-file", str(tracks), *base)
        self.assertEqual((rc, json.loads(out)["subqueen"]), (0, "written"))
        for bad in ("alpha-typo", "gamma-old"):                       # unregistered / archived
            rc, out = self.cli({"HERDR_PANE_ID": "w1:p2"}, "--subqueen", bad, "--tracks-file", str(tracks), *base)
            d = json.loads(out)
            self.assertEqual((rc, d["subqueen"], d["registered"]), (2, "unregistered", ["alpha-track1", "beta-lab"]))
        rc, out = self.cli({"HERDR_PANE_ID": "w1:p2"}, "--subqueen", "alpha-typo", "--tracks-file", str(tracks),
                           "--queen-pid", "400")
        self.assertEqual(rc, 2)
        self.assertIn("--allow-unregistered", out)
        self.assertEqual(list(self.entries()), ["w1:p1"], "refused claims must not write")
        rc, _ = self.cli({"HERDR_PANE_ID": "w1:p2", "MUSEHIVE_TRACKS_FILE": str(tracks)},   # env path also works
                         "--subqueen", "alpha-typo", *base)
        self.assertEqual(rc, 2)
        rc, _ = self.cli({"HERDR_PANE_ID": "w1:p2"}, "--subqueen", "alpha-typo", "--tracks-file", str(tracks),
                         "--allow-unregistered", *base)
        self.assertEqual(rc, 0)
        rc, _ = self.cli({"HERDR_PANE_ID": "w1:p3"}, "--subqueen", "delta", "--tracks-file", "", *base)
        self.assertEqual(rc, 0)                                         # "" disables the check
        rc, _ = self.cli({"HERDR_PANE_ID": "w1:p4", "MUSEHIVE_TRACKS_FILE": str(Path(self.t) / "none.tsv")},
                         "--subqueen", "epsilon", *base)
        self.assertEqual(rc, 0)                                         # no registry file: unchanged behaviour
        self.assertEqual(set(self.entries()), {"w1:p1", "w1:p2", "w1:p3", "w1:p4"})

    def test_retire_by_pid_fallback(self):
        self.claim("gamma", 500)
        self.claim("delta", 400)
        self.assertEqual(hu.retire_subqueen_claim(self.sqf, start_pid=501, proc=self.t, env={})[0], "retired")
        self.assertEqual(list(self.entries()), ["pid:400"])
        self.assertEqual(hu.retire_subqueen_claim(self.sqf, start_pid=300, proc=self.t, env={}), ("not_found", None))


class Parse(unittest.TestCase):
    def test_parse(self):
        p = hu.parse_tailscale_serve_url
        self.assertIsNone(p(STATUS_2222, 8766))
        self.assertEqual(p(STATUS_8766, 8766), "https://host.tail1.ts.net:8766/")
        self.assertEqual(p(STATUS_MULTI, 8766), "https://host.tail1.ts.net:8766/")
        self.assertEqual(p(STATUS_MULTI, 3000), "https://host.tail1.ts.net/")
        self.assertIsNone(p("", 8766))


class Serve(unittest.TestCase):
    def runner(self, script):
        calls = []
        def run(args, timeout):
            calls.append(args)
            return script(args, len(calls))
        return run, calls

    def test_reuse(self):
        run, calls = self.runner(lambda a, n: (0, STATUS_8766, ""))
        self.assertEqual(hu.ensure_tailscale_serve(8766, run)[:2], ("reused", "https://host.tail1.ts.net:8766/"))
        self.assertEqual(len(calls), 1)

    def test_mount(self):
        run, calls = self.runner(lambda a, n: (0, STATUS_8766 if n == 3 else STATUS_2222, ""))
        self.assertEqual(hu.ensure_tailscale_serve(8766, run)[:2], ("mounted", "https://host.tail1.ts.net:8766/"))
        self.assertEqual(calls[1], ["serve", "--bg", "--https=8766", "http://127.0.0.1:8766"])

    def test_needs_action(self):
        def s(a, n):
            return (1, "", "HTTPS certificates not enabled") if "--bg" in a else (0, STATUS_2222, "")
        st, url, note = hu.ensure_tailscale_serve(8766, self.runner(s)[0])
        self.assertEqual((st, url), ("needs_action", None))
        self.assertIn("HTTPS certificates", note)


class Probe(unittest.TestCase):
    def test_probe_live(self):
        with tempfile.TemporaryDirectory() as t:
            steps = Path(t) / "steps.toml"
            steps.write_text('[[steps]]\nid = "a"\ngroup = "g"\ntitle = "A"\ncheck = "true"\nmanual = "x"\n')
            srv = wizard.serve(steps, 0, remote_readonly=True, hive=hive.live_cache(demo=True))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                res, crowned = hu.probe_server(port, "host.tail1.ts.net")
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["status"], {"index": 200, "shutdown": 403, "hive": 200})
                self.assertTrue(crowned)
                self.assertTrue(hu.listening(port))
            finally:
                srv.hive.close(); srv.shutdown(); srv.server_close()


class SkillLayout(unittest.TestCase):
    ROOT = Path(__file__).parent
    SKILL = ROOT / "skills" / "hive-up" / "SKILL.md"

    def test_pair_exists(self):
        self.assertTrue(self.SKILL.is_file())
        self.assertTrue((self.ROOT / "scripts" / "hive_up.py").is_file())

    def test_skill_names_and_points_at_script(self):
        t = self.SKILL.read_text(encoding="utf-8")
        self.assertIn("name: hive-up", t)
        self.assertIn("scripts/hive_up.py", t)

    def test_skill_has_no_personal_paths(self):
        t = self.SKILL.read_text(encoding="utf-8")
        for bad in ("/home/", "/Users/", "C:\\"):
            self.assertNotIn(bad, t)


if __name__ == "__main__":
    unittest.main()
