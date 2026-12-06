"""Offline tests for scripts/hive_up.py (no network, no cmd.exe)."""
import contextlib, importlib.util, io, json, tempfile, threading, unittest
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
            rc = hu.main(["--whoami", "--queen-file", str(qf), *extra])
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
