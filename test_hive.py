"""Tests for hive.py and /api/hive: run with `python3 -m unittest test_hive.py`.
All collectors are faked or fixture-backed; no test touches ~ or the network."""
import http.client
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import hive
import wizard

REPO = Path(hive.__file__).resolve().parent
TINY = 'steps = [{id = "x", group = "g", title = "t", check = "true", manual = "echo hi"}]\n'
SECRET = "SUPER-SECRET-PROMPT"
PRIVPATH = "/Users/nobody/private/keys"


def cache_of(specs, ctx=None, demo=False):
    c = hive.HiveCache(specs, ctx=ctx or {}, demo=demo)
    return c


def until(pred, timeout=3.0, step=0.02):
    """Refreshes are asynchronous by design: poll until the pool worker lands."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


class CacheMechanicsTest(unittest.TestCase):
    def make(self, specs, ctx=None):
        c = cache_of(specs, ctx)
        self.addCleanup(c.close)
        return c

    def test_payload_shape(self):
        c = self.make({"a": {"fn": lambda ctx: {"bees": [], "gate": {}},
                             "ttl": 1, "pool": "fast"}})
        d = c.get()
        for key in ("version", "etag", "mode", "observed_at", "collecting", "needs_you",
                    "bees", "gate", "quota", "config", "plugins", "coverage", "sources"):
            self.assertIn(key, d)
        self.assertFalse(d["coverage"]["boards"]["connected"])
        self.assertIn("看板未接入", d["coverage"]["boards"]["note"])
        self.assertNotIn("没有待办", json.dumps(d, ensure_ascii=False))

    def test_single_flight_under_concurrency(self):
        box = {"n": 0}

        def fn(ctx):
            box["n"] += 1
            time.sleep(0.05)
            return {"status": "ok"}
        c = self.make({"a": {"fn": fn, "ttl": 60, "pool": "fast"}})
        gate = threading.Barrier(3)

        def work():
            gate.wait()
            c.get()
        ts = [threading.Thread(target=work) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(box["n"], 1)

    def test_lazy_refresh_only_when_asked(self):
        box = {"n": 0}
        c = self.make({"a": {"fn": lambda ctx: box.__setitem__("n", box["n"] + 1) or {"ok": 1},
                             "ttl": 0.2, "pool": "fast"}})
        c.get()
        self.assertTrue(until(lambda: box["n"] == 1))
        time.sleep(0.6)              # > 2 TTLs with nobody asking: nothing happens
        self.assertEqual(box["n"], 1)
        c.get()                      # an expired ask schedules exactly one refresh
        self.assertTrue(until(lambda: box["n"] == 2))

    def test_force_marks_expired_but_still_single_flight(self):
        box = {"n": 0}
        c = self.make({"a": {"fn": lambda ctx: box.__setitem__("n", box["n"] + 1)
                             or time.sleep(0.05) or {"ok": 1}, "ttl": 60, "pool": "fast"}})
        c.force_interval = 0           # this test wants force to re-read instantly
        c.get()
        self.assertTrue(until(lambda: box["n"] == 1))
        c.get(force=True)
        c.get(force=True)            # in-flight refresh is shared, never doubled
        self.assertTrue(until(lambda: box["n"] == 2))
        self.assertEqual(box["n"], 2)

    def test_force_refresh_is_rate_limited_per_source(self):
        box = {"n": 0}
        c = self.make({"a": {"fn": lambda ctx: box.__setitem__("n", box["n"] + 1)
                             or {"ok": 1}, "ttl": 60, "pool": "fast"}})
        c.force_interval = 0.3
        c.get()
        self.assertTrue(until(lambda: box["n"] == 1
                              and c.sources["a"].stamp is not None))
        time.sleep(0.35)                 # age the last refresh past the interval
        stamp1 = c.sources["a"].stamp
        c.get(force=True)
        self.assertTrue(until(lambda: box["n"] == 2
                              and c.sources["a"].stamp != stamp1))
        c.get(force=True)
        c.get(force=True)                # hammered inside the window: no extra calls
        time.sleep(0.15)
        self.assertEqual(box["n"], 2)
        time.sleep(0.35)                 # window passed: a later force runs again
        c.get(force=True)
        self.assertTrue(until(lambda: box["n"] == 3))

    def test_cold_wait_paints_fast_while_slow_collects(self):
        slow_release = threading.Event()
        self.addCleanup(slow_release.set)

        def slow(ctx):
            slow_release.wait(30)
            return {"status": "ok"}
        c = self.make({"fast": {"fn": lambda ctx: {"bees": [{"id": "b1"}], "gate": {"x": 1}},
                                "ttl": 1, "pool": "fast"},
                       "slow": {"fn": slow, "ttl": 1, "pool": "slow"}})
        t0 = time.monotonic()
        d = c.get()
        dt = time.monotonic() - t0
        self.assertLess(dt, 2.0, "cold paint must not wait on a 30 s slow source")
        self.assertEqual(d["bees"], [{"id": "b1"}])
        self.assertEqual(d["sources"]["slow"]["status"], "collecting")
        self.assertIn("slow", d["collecting"])

    def test_warm_get_p95_under_150ms(self):
        c = self.make({f"s{i}": {"fn": lambda ctx: {"status": "ok"}, "ttl": 60,
                                 "pool": "fast" if i < 3 else "slow"} for i in range(6)})
        c.get()
        durs = []
        for _ in range(20):
            t0 = time.perf_counter()
            c.get()
            durs.append(time.perf_counter() - t0)
        p95 = sorted(durs)[int(len(durs) * 0.95) - 1]
        self.assertLess(p95, 0.150, f"warm p95 {p95 * 1000:.1f}ms")

    def test_ttl_refresh_and_change_visible(self):
        box = {"n": 0}

        def fn(ctx):
            box["n"] += 1
            return {"status": "ok", "bees": [{"id": f"b{box['n']}"}]}
        c = self.make({"a": {"fn": fn, "ttl": 60, "pool": "fast"}})
        c.force_interval = 0           # this test wants force to re-read instantly
        self.assertTrue(until(lambda: c.get()["bees"] == [{"id": "b1"}]))
        c.get(force=True)            # manual refresh: scheduled async, still single-flight
        self.assertTrue(until(lambda: box["n"] == 2))
        self.assertEqual(c.get()["bees"], [{"id": "b2"}])  # visible well inside 10 s

    def test_failure_keeps_last_good_value_and_its_observed_at(self):
        box = {"fail": False}

        def fn(ctx):
            if box["fail"]:
                raise RuntimeError("upstream exploded")
            return {"status": "ok", "bees": [{"id": "good"}], "reason": None}
        c = self.make({"a": {"fn": fn, "ttl": 0.2, "pool": "fast"}})
        d1 = c.get()
        stamp = d1["sources"]["a"]["observed_at"]
        box["fail"] = True
        time.sleep(0.3)
        self.assertTrue(until(lambda: c.get()["sources"]["a"]["status"] == "stale"))
        d2 = c.get()
        self.assertIn("exploded", d2["sources"]["a"]["error"])
        self.assertEqual(d2["sources"]["a"]["observed_at"], stamp)  # never forged fresh
        self.assertEqual(d2["bees"], [{"id": "good"}])              # valid data preserved

    def test_unavailable_is_a_clean_observation_not_an_error(self):
        c = self.make({"a": {"fn": lambda ctx: (_ for _ in ()).throw(hive.Unavailable("x 未接入")),
                             "ttl": 0.2, "pool": "fast"}})
        meta = c.get()["sources"]["a"]
        self.assertEqual(meta["status"], "unavailable")
        self.assertEqual(meta["reason"], "x 未接入")

    def test_compose_never_mutates_cached_bees(self):
        stamp = datetime.now().astimezone().isoformat(timespec="seconds")
        pane = {"id": "pane-w1:p1", "source": "fleet", "pane": "w1:p1",
                "status": "working", "corr": {"pane": "w1:p1", "session": "tok-1"},
                "observed_at": stamp}
        sess = {"id": "session-tok-1", "source": "session", "role": "worker",
                "status": "working", "corr": {"pane": "w1:p1", "token": "tok-1"},
                "observed_at": stamp}
        c = self.make({"fleet": {"fn": lambda ctx: {"status": "ok", "bees": [pane]},
                                 "ttl": 60, "pool": "fast"},
                       "sessions": {"fn": lambda ctx: {"status": "ok", "mode": "snapshot",
                                                      "bees": [sess]},
                                    "ttl": 60, "pool": "fast"}})
        self.assertTrue(until(lambda: any(b.get("sources") == ["fleet", "session"]
                                          for b in c.get()["bees"])))
        d1, d2 = c.get(), c.get()
        self.assertEqual(d1["bees"], d2["bees"])
        self.assertEqual(d1["etag"], d2["etag"])
        self.assertEqual(len(d2["bees"]), 1)
        merged = d2["bees"][0]
        self.assertEqual(merged["sources"], ["fleet", "session"])
        self.assertNotIn("corr", merged)
        self.assertIn("corr", pane,
                      "the cached payload must keep its corr for the next call")
        self.assertNotIn("sources", pane)

    def test_etag_changes_only_with_content(self):
        box = {"v": 0}
        c = self.make({"a": {"fn": lambda ctx: {"status": "ok",
                                                "bees": [{"id": f"b{box['v']}"}]},
                             "ttl": 0.2, "pool": "fast"}})
        e1 = c.get()["etag"]
        self.assertEqual(c.get()["etag"], e1)
        box["v"] = 1
        time.sleep(0.3)
        self.assertTrue(until(lambda: c.get()["etag"] != e1))

    def test_etag_ignores_observed_at_but_tracks_real_changes(self):
        box = {"n": 0, "bee": "b1"}

        def fn(ctx):
            box["n"] += 1
            return {"status": "ok",
                    "bees": [{"id": box["bee"], "observed_at": f"t{box['n']}"}],
                    "gate": {"load": 1.0, "observed_at": f"t{box['n']}"}}
        c = self.make({"a": {"fn": fn, "ttl": 0.15, "pool": "fast"}})
        e1 = c.get()["etag"]
        time.sleep(0.25)
        self.assertTrue(until(lambda: c.get()["gate"]["observed_at"] != "t1"),
                        "the source never refreshed")
        self.assertEqual(c.get()["etag"], e1,
                         "a fresh observed_at alone must keep the ETag")
        box["bee"] = "b2"
        self.assertTrue(until(lambda: c.get()["etag"] != e1))


class CollectorTest(unittest.TestCase):
    def ctx(self, **kw):
        base = {"proc_dir": Path("/nonexistent-proc"), "io_path": "/nonexistent-io",
                "machine_toml": Path("/nonexistent-machine.toml"), "roster": None,
                "run": lambda argv, timeout: (_ for _ in ()).throw(AssertionError("no run")),
                "which": lambda n: None, "hive_script": None}
        base.update(kw)
        return base

    def fake_proc(self, root, with_times=True):
        entries = {
            100: b"/usr/bin/claude\x00-p\x00" + SECRET.encode() + b"\x00" + PRIVPATH.encode(),
            200: b"codex\x00exec\x00--json",
            201: b"codex\x00-p\x00work\x00--json",      # -p is a profile flag: interactive
            300: b"devin\x00",
            400: b"/bin/bash\x00-c\x00claude",
            500: b"node\x00--max-old-space-size=4096\x00/opt/claude\x00--print",
        }
        for pid, raw in entries.items():
            d = root / str(pid)
            d.mkdir()
            (d / "cmdline").write_bytes(raw)
            if with_times:
                # comm carries parens+spaces on purpose: field 22 is only safe
                # when counted after the LAST ')'. starttime = pid * 10 ticks.
                (d / "stat").write_text(
                    f"{pid} (weird (comm) x) S " + " ".join(["1"] * 18 + [str(pid * 10)]))
        if with_times:
            (root / "stat").write_text("cpu 1 2 3\nbtime 1700000000\nprocs 1\n")

    def test_local_procs_allowlisted_and_never_leak_argv(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proc"
            root.mkdir()
            self.fake_proc(root)
            io = Path(td) / "io"
            io.write_text("some avg10=0.5\nfull avg10=0.40 avg60=0.3 avg300=0.2 total=1\n")
            v = hive.collect_local(self.ctx(proc_dir=root, io_path=str(io),
                                            load=0.5, cores=4))
            bees = {b["id"]: b for b in v["bees"]}
            self.assertEqual(set(bees), {"proc-claude-100", "proc-codex-200",
                                         "proc-codex-201", "proc-devin-300",
                                         "proc-claude-500"})
            self.assertEqual(bees["proc-claude-100"]["mode"], "headless")   # claude -p
            self.assertEqual(bees["proc-codex-200"]["mode"], "headless")    # codex exec
            self.assertEqual(bees["proc-codex-201"]["mode"], "interactive")  # codex -p = profile
            self.assertEqual(bees["proc-devin-300"]["mode"], "interactive")
            self.assertEqual(bees["proc-claude-500"]["mode"], "headless")   # node script --print
            for b in v["bees"]:
                self.assertEqual(set(b), {"id", "name", "kind", "pid", "mode", "status",
                                          "zone", "fresh", "source", "observed_at",
                                          "started_at"})
            clk = os.sysconf("SC_CLK_TCK")
            self.assertEqual(bees["proc-claude-100"]["pid"], 100)
            self.assertAlmostEqual(bees["proc-claude-100"]["started_at"],
                                   1700000000 + 1000 / clk, places=6)
            self.assertAlmostEqual(bees["proc-claude-500"]["started_at"],
                                   1700000000 + 5000 / clk, places=6)
            blob = json.dumps(v, ensure_ascii=False)
            for leak in (SECRET, PRIVPATH, "--json", "cmdline"):
                self.assertNotIn(leak, blob)
            self.assertEqual(v["gate"]["io_avg10"], 0.4)
            self.assertEqual(v["gate"]["verdict"], "ok")

    def test_local_procs_start_times_degrade_cleanly(self):
        """Without /proc/stat btime or a <pid>/stat file the bees still appear —
        started_at is simply absent (the anti-PID-reuse check then refuses)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "proc"
            root.mkdir()
            self.fake_proc(root, with_times=False)
            v = hive.collect_local(self.ctx(proc_dir=root, io_path="/nonexistent-io",
                                            load=0.5, cores=4))
            bees = {b["id"]: b for b in v["bees"]}
            self.assertEqual(bees["proc-claude-100"]["pid"], 100)
            for b in v["bees"]:
                self.assertNotIn("started_at", b)

    def test_lstart_epoch_parses_ctime(self):
        v = hive._lstart_epoch("Sun Nov 29 21:51:00 2026")
        self.assertIsInstance(v, float)
        self.assertGreater(v, 0)
        self.assertEqual(time.localtime(v)[:3], (2026, 11, 29))
        for bad in ("", "not a time", None, 42):
            self.assertIsNone(hive._lstart_epoch(bad))

    def test_gate_wait_reasons(self):
        base = self.ctx(load=99.0, cores=4, io_path="/nonexistent-io")
        g = hive.gate_reading(base)
        self.assertEqual(g["verdict"], "wait")
        self.assertIn("load 99.0", g["reason"])
        self.assertEqual(g["io_state"], "n/a")
        with tempfile.TemporaryDirectory() as td:
            io = Path(td) / "io"
            io.write_text("gibberish\n")
            g = hive.gate_reading(self.ctx(load=0.1, cores=4, io_path=str(io)))
            self.assertEqual(g["verdict"], "wait")
            self.assertEqual(g["io_state"], "unreadable")
            io.write_text("some avg10=0.5\nfull avg10=44.0 avg60=0 avg300=0 total=1\n")
            g = hive.gate_reading(self.ctx(load=0.1, cores=4, io_path=str(io)))
            self.assertEqual(g["verdict"], "wait")
            self.assertIn("io full avg10", g["reason"])

    def test_gate_reads_machine_toml_thresholds(self):
        with tempfile.TemporaryDirectory() as td:
            m = Path(td) / "machine.toml"
            m.write_text('[swarm]\nload_factor = 2\nio_full_max = 10\n')
            g = hive.gate_reading(self.ctx(load=5.0, cores=4, machine_toml=m,
                                           io_path="/nonexistent-io"))
            self.assertEqual(g["limit"], 8.0)
            self.assertEqual(g["io_max"], 10.0)
            self.assertEqual(g["verdict"], "ok")

    def test_fleet_needs_you_bugfix_and_allowlist(self):
        raw = {"agents": [
            {"pane": "w1:p1", "agent": "claude", "status": "working", "class": "working",
             "workspace": "w1", "title": "t", "labels": {"need": "等拍板"}},
            {"pane": "w1:p2", "agent": "codex", "status": "blocked", "class": "needs-you",
             "workspace": "w1", "labels": {}},
            {"pane": "w2:p9", "agent": "devin", "status": "working", "class": "working",
             "workspace": "w2", "title": "x" * 200 + SECRET, "labels": {},
             "cwd": PRIVPATH},
        ], "stale_labels": [], "workspaces": [{"workspace": "w1", "label": "一号"}]}
        ctx = self.ctx(which=lambda n: "/usr/bin/my-rules",
                       run=lambda argv, timeout: json.dumps(raw))
        v = hive.collect_fleet(ctx)
        panes = {n["pane"] for n in v["needs_you"]}
        self.assertEqual(panes, {"w1:p1", "w1:p2"},
                         "working status must not mask a need label")
        why = {n["pane"]: n["reason"] for n in v["needs_you"]}
        self.assertIn("标签", why["w1:p1"])
        self.assertIn("blocked", why["w1:p2"])
        blob = json.dumps(v, ensure_ascii=False)
        self.assertNotIn(PRIVPATH, blob)
        self.assertNotIn("cwd", {k for b in v["bees"] for k in b})
        self.assertLessEqual(max(len(b["title"]) for b in v["bees"]), 80)
        self.assertEqual({b["id"] for b in v["bees"]},
                         {"pane-w1:p1", "pane-w1:p2", "pane-w2:p9"})
        self.assertEqual(v["bees"][0]["workspace_label"], "一号")

    def test_fleet_unavailable_without_my_rules(self):
        self.assertRaises(hive.Unavailable, hive.collect_fleet, self.ctx())
        ctx = self.ctx(which=lambda n: "/x", run=lambda a, timeout: "not json")
        self.assertRaises(hive.Unavailable, hive.collect_fleet, ctx)

    def test_fleet_need_labels_use_word_boundaries(self):
        raw = {"agents": [
            {"pane": "w1:p1", "agent": "claude", "status": "working", "class": "working",
             "workspace": "w1", "title": "t", "labels": {"task": "build"}},
            {"pane": "w1:p2", "agent": "claude", "status": "working", "class": "working",
             "workspace": "w1", "title": "t", "labels": {"note": "needle work"}},
            {"pane": "w1:p3", "agent": "claude", "status": "working", "class": "working",
             "workspace": "w1", "title": "t", "labels": {"note": "need review"}},
        ]}
        ctx = self.ctx(which=lambda n: "/usr/bin/my-rules",
                       run=lambda argv, timeout: json.dumps(raw))
        v = hive.collect_fleet(ctx)
        self.assertEqual({n["pane"] for n in v["needs_you"]}, {"w1:p3"},
                         "'task' and 'needle' must not trip the need pattern")

    def test_fleet_scrubs_home_paths_from_title_and_labels(self):
        raw = {"agents": [
            {"pane": "w1:p1", "agent": "claude", "status": "working", "class": "working",
             "workspace": "w1", "title": "editing /home/alice/secret/notes.txt",
             "labels": {"need": "see /Users/bob/private"}},
        ]}
        ctx = self.ctx(which=lambda n: "/x", run=lambda a, timeout: json.dumps(raw))
        v = hive.collect_fleet(ctx)
        blob = json.dumps(v, ensure_ascii=False)
        self.assertNotIn("/home/alice", blob)
        self.assertNotIn("/Users/bob", blob)
        self.assertIn("~/secret/notes.txt", v["bees"][0]["title"])
        self.assertEqual(v["bees"][0]["labels"]["need"], "see ~/private")
        self.assertIn("~/private", v["needs_you"][0]["reason"])

    def test_sessions_bees_and_correlation_keys(self):
        with tempfile.TemporaryDirectory() as td:
            fresh = datetime.now().astimezone().isoformat(timespec="seconds")
            old = (datetime.now().astimezone() - timedelta(hours=3)).isoformat(timespec="seconds")
            Path(td, "a.json").write_text(json.dumps(
                {"token": "tok-live", "status": "working", "updated_at": fresh,
                 "pane": "w9:p9", "prompt": SECRET}))
            Path(td, "b.json").write_text(json.dumps(
                {"name": "old-bee", "status": "sleeping", "updated_at": old}))
            v = hive.collect_sessions(self.ctx(roster=td))
            self.assertEqual(v["mode"], "snapshot")
            by = {b["id"]: b for b in v["bees"]}
            self.assertEqual(by["session-tok-live"]["zone"], "working")
            self.assertEqual(by["session-tok-live"]["corr"]["pane"], "w9:p9")
            self.assertEqual(by["session-old-bee"]["zone"], "resting")
            self.assertFalse(by["session-old-bee"]["fresh"])
            self.assertNotIn(SECRET, json.dumps(v, ensure_ascii=False))
            self.assertEqual(hive.collect_sessions(self.ctx(roster=td + "-missing"))["mode"], "error")

    def test_session_zone_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            fresh = datetime.now().astimezone().isoformat(timespec="seconds")
            old = (datetime.now().astimezone() - timedelta(hours=3)) \
                .isoformat(timespec="seconds")
            Path(td, "a.json").write_text(json.dumps(
                {"name": "just-now", "status": "working", "updated_at": fresh}))
            Path(td, "b.json").write_text(json.dumps(
                {"name": "stale-wait", "status": "waiting", "updated_at": old}))
            # age exactly 0.0 still counts as fresh — not `or 1e9`
            with patch.object(hive, "age_seconds", return_value=0.0):
                by = {b["id"]: b for b in hive.collect_sessions(self.ctx(roster=td))["bees"]}
            self.assertTrue(by["session-just-now"]["fresh"])
            self.assertEqual(by["session-just-now"]["zone"], "working")
            by = {b["id"]: b for b in hive.collect_sessions(self.ctx(roster=td))["bees"]}
            self.assertEqual(by["session-stale-wait"]["zone"], "resting",
                             "an expired waiting record rests instead of begging")

    def test_sessions_missing_default_dir_is_empty(self):
        with tempfile.TemporaryDirectory() as td, \
                patch.dict("os.environ", {"XDG_STATE_HOME": td}):
            v = hive.collect_sessions(self.ctx())
            self.assertEqual(v["mode"], "empty")
            self.assertEqual(v["bees"], [])

    def test_merge_only_on_explicit_fresh_correlation(self):
        fleet = {"id": "pane-w9:p9", "source": "fleet", "pane": "w9:p9",
                 "corr": {"pane": "w9:p9", "session": "tok-live"}, "model": "X",
                 "status": "working"}
        sess = {"id": "session-tok-live", "source": "session", "role": "worker",
                "model": "Claude", "status": "working",
                "corr": {"pane": "w9:p9", "token": "tok-live"},
                "observed_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        stale = dict(sess, id="session-old",
                     observed_at=(datetime.now().astimezone()
                                  - timedelta(hours=49)).isoformat(timespec="seconds"))
        wrong = dict(sess, id="session-wrong",
                     corr={"pane": "wOTHER", "token": "tok-other"})
        out = hive.merge_bees([dict(fleet), dict(sess), dict(stale), dict(wrong)])
        self.assertEqual(len(out), 3)
        merged = next(b for b in out if b["id"] == "pane-w9:p9")
        self.assertEqual(merged["sources"], ["fleet", "session"])
        self.assertEqual(merged["session_status"], "working")
        self.assertIn("session-old", {b["id"] for b in out})   # stale never merges
        self.assertIn("session-wrong", {b["id"] for b in out})  # no name guessing

    def test_merge_window_matches_session_freshness(self):
        self.assertEqual(hive.MERGE_FRESH_S, hive.SESSION_FRESH_S)
        pane = {"id": "pane-w1:p1", "source": "fleet", "pane": "w1:p1",
                "corr": {"pane": "w1:p1"}, "status": "working"}
        two_h = (datetime.now().astimezone() - timedelta(hours=2)) \
            .isoformat(timespec="seconds")
        sess = {"id": "session-s2", "source": "session", "status": "sleeping",
                "corr": {"pane": "w1:p1"}, "observed_at": two_h}
        out = hive.merge_bees([pane, sess])
        self.assertEqual({b["id"] for b in out}, {"pane-w1:p1", "session-s2"},
                         "a record older than SESSION_FRESH_S must not merge into a pane")

    def _quota_panel(self):
        return {"hive": 1, "panel": "swarm-quota", "title": "额度",
                "observed_at": "2026-11-29T19:00:00+01:00", "status": "partial",
                "sections": [
                    {"heading": "claude", "columns": ["窗口", "剩余", "重置", "采集"],
                     "rows": [["5h", "72%", "12-01 01:00 CET", "11-29 19:00 CET"],
                              ["周", "待刷新", "未知", "11-29 19:00 CET"]]},
                    {"heading": "devin", "columns": ["窗口", "剩余", "重置", "采集"],
                     "rows": [], "note": "未知 · 该版本的读取方式仅支持 macOS"}]}

    def test_quota_bars_preserve_vendor_sample_times(self):
        ctx = self.ctx(hive_script="/skills/swarm-hive/scripts/hive.py",
                       run=lambda argv, timeout: json.dumps([self._quota_panel()]))
        v = hive.collect_quota(ctx)
        self.assertEqual(v["status"], "partial")
        self.assertEqual(v["observed_at"], "2026-11-29T19:00:00+01:00")
        claude, devin = v["vendors"]
        self.assertEqual(claude["windows"][0]["pct"], 72.0)
        self.assertIsNone(claude["windows"][1]["pct"])          # 待刷新 stays text-only
        self.assertEqual(claude["windows"][0]["observed_at"], "11-29 19:00 CET")
        self.assertEqual(devin["status"], "unavailable")
        self.assertIn("macOS", devin["note"])

    def test_quota_unavailable_without_hive_script(self):
        self.assertRaises(hive.Unavailable, hive.collect_quota, self.ctx())

    def test_config_keeps_only_lineup_and_merge_sections(self):
        panel = {"hive": 1, "panel": "swarm-config", "title": "配置",
                 "observed_at": "t", "status": "ok",
                 "sections": [
                     {"heading": "阵容 · 本机默认", "columns": ["角色", "选择", "来源"],
                      "rows": [["工蜂", "Claude", "内置"]]},
                     {"heading": "阵容 · 看板决定", "columns": ["看板", "#", "原话", "范围"],
                      "rows": [["r", "1", SECRET, "s"]]},
                     {"heading": "合并规则 · queen 0.5", "columns": ["类别", "范围", "记录"],
                      "rows": [["第 3 类", "公开界面", "用户验收"]]},
                     {"heading": "在跑的进程", "columns": ["种类", "个数", "命令"],
                      "rows": [["claude", "1", PRIVPATH]]}]}
        ctx = self.ctx(hive_script="/x/hive.py",
                       run=lambda argv, timeout: json.dumps([panel]))
        v = hive.collect_config(ctx)
        self.assertEqual([s["heading"] for s in v["sections"]],
                         ["阵容 · 本机默认", "合并规则 · queen 0.5"])
        blob = json.dumps(v, ensure_ascii=False)
        self.assertNotIn(SECRET, blob)      # board quotes are never forwarded
        self.assertNotIn(PRIVPATH, blob)    # process snippets are never forwarded

    def skills_root(self, root):
        (root / "swarm-hive/scripts").mkdir(parents=True)
        (root / "swarm-hive/scripts/hive.py").write_text("# stub\n")
        for name, toml in {
            "swarm-quota": 'id="swarm-quota"\n[hive]\npanel="scripts/q.py"\ntitle="额度"\n',
            "extra-panel": 'id="extra-panel"\n[hive]\npanel="scripts/x.py"\ntitle="扩展"\n',
            "no-hive": 'id="no-hive"\n',
        }.items():
            (root / name).mkdir()
            (root / name / "skill.toml").write_text(toml)
        return root / "swarm-hive/scripts/hive.py"

    def test_plugins_summary_and_exclusions(self):
        with tempfile.TemporaryDirectory() as td:
            script = self.skills_root(Path(td))
            self.assertEqual([p["id"] for p in hive.discover_plugins(script)], ["extra-panel"])
            panel = {"hive": 1, "panel": "extra-panel", "title": "扩展", "status": "ok",
                     "observed_at": "t0", "sections": [{"heading": "h", "columns": [], "rows": []}]}
            ctx = self.ctx(hive_script=str(script),
                           run=lambda argv, timeout: json.dumps([panel]))
            v = hive.collect_plugins(ctx)
            self.assertEqual(v["plugins"], [{"id": "extra-panel", "title": "扩展",
                                             "status": "ok", "observed_at": "t0",
                                             "section_count": 1}])

    def test_plugin_detail_validation(self):
        with tempfile.TemporaryDirectory() as td:
            script = self.skills_root(Path(td))
            panel = {"hive": 1, "panel": "extra-panel", "title": "扩展", "status": "ok",
                     "observed_at": "t", "sections": []}
            ctx = self.ctx(hive_script=str(script),
                           run=lambda argv, timeout: json.dumps([panel]))
            c = cache_of({}, ctx)
            self.addCleanup(c.close)
            code, body = c.plugin_detail("extra-panel")
            self.assertEqual(code, 200)
            self.assertEqual(body["panel"], "extra-panel")
            self.assertEqual(c.plugin_detail("nope")[0], 404)
            self.assertEqual(c.plugin_detail("bad id")[0], 404)
        demo = hive.live_cache(demo=True)
        self.addCleanup(demo.close)
        self.assertEqual(demo.plugin_detail("extra-panel")[0], 403)

    def test_plugin_detail_never_waits_on_the_slow_pool(self):
        with tempfile.TemporaryDirectory() as td:
            script = self.skills_root(Path(td))
            panel = {"hive": 1, "panel": "extra-panel", "title": "扩展",
                     "status": "ok", "observed_at": "t", "sections": []}
            ctx = self.ctx(hive_script=str(script),
                           run=lambda argv, timeout: json.dumps([panel]))
            hog = threading.Event()
            self.addCleanup(hog.set)
            c = cache_of({"quota": {"fn": lambda ctx: hog.wait(30) or {"status": "ok"},
                                    "ttl": 1, "pool": "slow"},
                          "config": {"fn": lambda ctx: hog.wait(30) or {"status": "ok"},
                                     "ttl": 1, "pool": "slow"}}, ctx)
            self.addCleanup(c.close)
            c.get()                              # both slow workers now hogged
            self.assertTrue(until(lambda: c.sources["quota"].fut is not None
                                  and c.sources["config"].fut is not None))
            t0 = time.monotonic()
            code, body = c.plugin_detail("extra-panel")
            self.assertLess(time.monotonic() - t0, 5,
                            "expansion queued behind saturated slow workers")
            self.assertEqual((code, body["panel"]), (200, "extra-panel"))
            gate = threading.Barrier(3)
            codes = []
            ts = [threading.Thread(
                target=lambda: (gate.wait(), codes.append(c.plugin_detail("extra-panel")[0])))
                for _ in range(2)]
            for t in ts:
                t.start()
            gate.wait()
            for t in ts:
                t.join(5)
            self.assertEqual(codes, [200, 200], "concurrent expansions single-flight cleanly")


class DemoPayloadTest(unittest.TestCase):
    def test_demo_hive_is_rich_and_clearly_labeled(self):
        c = hive.live_cache(demo=True)
        self.addCleanup(c.close)
        d = c.get()
        for _ in range(40):          # slow lanes land asynchronously; wait for them
            if d["quota"].get("vendors") and d["plugins"] and d["boards"]:
                break
            time.sleep(0.05)
            d = c.get()
        self.assertEqual(d["mode"], "demo")
        self.assertEqual(len(d["bees"]), 8)
        self.assertEqual(len(d["needs_you"]), 2)
        zones = {b["zone"] for b in d["bees"]}
        self.assertEqual(zones, {"working", "attention", "resting"})
        self.assertEqual({v["vendor"] for v in d["quota"]["vendors"]},
                         {"claude", "codex", "devin", "antigravity"})
        self.assertTrue(any(v["status"] == "unavailable" for v in d["quota"]["vendors"]))
        self.assertEqual(d["gate"]["verdict"], "ok")
        self.assertEqual(len(d["plugins"]), 1)
        self.assertTrue(d["coverage"]["boards"]["connected"])
        self.assertEqual(d["boards"][0]["board"], "demo/example#1")
        blob = json.dumps(d, ensure_ascii=False)
        self.assertNotIn("github.com", blob)
        e1, e2 = d["etag"], c.get()["etag"]
        self.assertEqual(e1, e2, "demo payload is stable: repeated polls stay 304-able")

    def test_live_cache_ttl_layout(self):
        c = hive.live_cache()
        self.addCleanup(c.close)
        ttls = {n: (s.ttl, s.pool) for n, s in c.sources.items()}
        self.assertEqual(ttls["local"], (hive.FAST_TTL, "fast"))
        self.assertEqual(ttls["fleet"], (hive.FAST_TTL, "fast"))
        self.assertEqual(ttls["sessions"], (hive.FAST_TTL, "fast"))
        self.assertEqual(ttls["quota"], (90.0, "slow"))
        self.assertEqual(ttls["config"], (60.0, "slow"))
        self.assertEqual(ttls["plugins"], (60.0, "slow"))
        self.assertEqual(ttls["boards"], (hive.BOARD_TTL, "slow"))


class DefaultRunTest(unittest.TestCase):
    @staticmethod
    def _pid_gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def test_timeout_kills_the_whole_process_group(self):
        with self.assertRaises(subprocess.TimeoutExpired) as e:
            hive.default_run(["sh", "-c", "sleep 60 & echo $!; sleep 60"], timeout=0.5)
        out = e.exception.output or b""
        if isinstance(out, bytes):
            out = out.decode()
        grandchild = int(out.strip().splitlines()[0])
        self.assertTrue(until(lambda: self._pid_gone(grandchild), timeout=3),
                        "background grandchild survived the group kill")

    def test_success_and_failure_contract(self):
        self.assertEqual(hive.default_run(["echo", "hi"], timeout=5).strip(), "hi")
        with self.assertRaises(RuntimeError) as e:
            hive.default_run(["sh", "-c", "echo boom >&2; exit 3"], timeout=5)
        self.assertIn("exit 3", str(e.exception))
        self.assertIn("boom", str(e.exception))

    def test_close_kills_tracked_subprocesses(self):
        c = cache_of({"a": {"fn": lambda ctx: ctx["run"](["sleep", "60"], timeout=60),
                            "ttl": 60, "pool": "fast"}},
                     ctx={"run": hive.default_run})
        self.addCleanup(c.close)
        t = threading.Thread(target=c.get)
        t.start()
        self.assertTrue(until(lambda: hive._RUN_PROCS, timeout=3),
                        "collector subprocess was never tracked")
        c.close()
        self.assertTrue(until(lambda: all(p.poll() is not None for p in hive._RUN_PROCS),
                              timeout=3),
                        "close() left a collector subprocess running")
        t.join(5)


class HttpTest(unittest.TestCase):
    """/api/hive over a real server: auth, Host guard, ETag/304, latency, fan-in."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        steps = Path(self.tmp.name) / "steps.toml"
        steps.write_text(TINY)
        self.srv = wizard.serve(steps, port=0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def attach(self, specs=None, ctx=None, demo=False):
        c = hive.live_cache(demo=True) if demo else cache_of(specs or {}, ctx)
        self.srv.hive = c
        self.addCleanup(c.close)
        return c

    def get(self, path, token=True, headers=None):
        req = urllib.request.Request(self.url + path, headers=headers or {})
        if token:
            req.add_header("X-Wizard-Token", self.srv.token if token is True else token)
        return urllib.request.urlopen(req)

    def test_hive_endpoint_guard_and_payload(self):
        self.attach({"a": {"fn": lambda ctx: {"bees": []}, "ttl": 1, "pool": "fast"}})
        for token in (False, "bad"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get("/api/hive", token=token)
            self.assertEqual(e.exception.code, 403)
        with self.get("/api/hive") as r:
            self.assertEqual(r.status, 200)
            self.assertIn("ETag", r.headers)
            d = json.loads(r.read())
        self.assertIn("sources", d)
        self.assertIn("etag", d)

    def test_foreign_host_gets_403(self):
        self.attach()
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        conn.request("GET", "/api/hive",
                     headers={"Host": "evil.example.com", "X-Wizard-Token": self.srv.token})
        resp = conn.getresponse()
        self.assertEqual(resp.status, 403)
        conn.close()

    def test_if_none_match_304_empty_body(self):
        self.attach({"a": {"fn": lambda ctx: {"bees": []}, "ttl": 60, "pool": "fast"}})
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        hdrs = {"X-Wizard-Token": self.srv.token}
        conn.request("GET", "/api/hive", headers=hdrs)
        r1 = conn.getresponse(); r1.read()
        etag = r1.getheader("ETag")
        self.assertTrue(etag)
        conn.request("GET", "/api/hive", headers={**hdrs, "If-None-Match": etag})
        r2 = conn.getresponse()
        body = r2.read()
        conn.close()
        self.assertEqual(r2.status, 304)
        self.assertEqual(body, b"")

    def test_live_poll_304s_on_semantic_noop_and_200s_on_real_change(self):
        box = {"n": 0, "bee": "b1"}

        def fn(ctx):
            box["n"] += 1
            return {"status": "ok",
                    "bees": [{"id": box["bee"], "observed_at": f"t{box['n']}"}]}
        c = self.attach({"a": {"fn": fn, "ttl": 0.2, "pool": "fast"}})
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_address[1])
        self.addCleanup(conn.close)
        hdrs = {"X-Wizard-Token": self.srv.token}
        conn.request("GET", "/api/hive", headers=hdrs)
        r1 = conn.getresponse()
        r1.read()
        etag = r1.getheader("ETag")
        self.assertTrue(etag)
        time.sleep(0.3)                      # TTL expires; re-sample changes only time
        c.get()
        self.assertTrue(until(lambda: box["n"] >= 2))
        conn.request("GET", "/api/hive", headers={**hdrs, "If-None-Match": etag})
        r2 = conn.getresponse()
        self.assertEqual(r2.status, 304,
                         "fresh observed_at alone must not churn the ETag")
        self.assertEqual(r2.read(), b"")
        box["bee"] = "b2"
        time.sleep(0.3)
        c.get()
        self.assertTrue(until(lambda: box["n"] >= 3))
        conn.request("GET", "/api/hive", headers={**hdrs, "If-None-Match": etag})
        r3 = conn.getresponse()
        body = json.loads(r3.read())
        self.assertEqual(r3.status, 200)
        self.assertEqual(body["bees"][0]["id"], "b2")
        self.assertNotEqual(r3.getheader("ETag"), etag)

    def test_http_p95_and_single_flight(self):
        box = {"n": 0}

        def fn(ctx):
            box["n"] += 1
            return {"status": "ok", "bees": []}
        self.attach({"a": {"fn": fn, "ttl": 60, "pool": "fast"}})
        self.get("/api/hive").read()
        durs = []
        for _ in range(20):
            t0 = time.perf_counter()
            self.get("/api/hive").read()
            durs.append(time.perf_counter() - t0)
        p95 = sorted(durs)[int(len(durs) * 0.95) - 1]
        self.assertLess(p95, 0.150, f"/api/hive warm p95 {p95 * 1000:.1f}ms")

        box2 = {"n": 0}
        c2 = cache_of({"b": {"fn": lambda ctx: box2.__setitem__("n", box2["n"] + 1)
                              or time.sleep(0.05) or {"ok": 1}, "ttl": 60, "pool": "fast"}})
        self.srv.hive = c2
        self.addCleanup(c2.close)
        gate = threading.Barrier(3)
        ts = [threading.Thread(target=lambda: (gate.wait(), self.get("/api/hive").read()))
              for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual(box2["n"], 1)

    def test_http_cold_under_2s_with_5s_slow_source(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.attach({"fast": {"fn": lambda ctx: {"bees": [{"id": "x"}]}, "ttl": 1,
                              "pool": "fast"},
                     "slow": {"fn": lambda ctx: release.wait(5) or {"ok": 1}, "ttl": 1,
                              "pool": "slow"}})
        t0 = time.monotonic()
        d = json.loads(self.get("/api/hive").read())
        dt = time.monotonic() - t0
        self.assertLess(dt, 2.0)
        self.assertEqual(d["bees"], [{"id": "x"}])
        self.assertIn("slow", d["collecting"])

    def test_hive_503_without_engine(self):
        self.srv.hive = None
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/api/hive")
        self.assertEqual(e.exception.code, 503)

    def test_plugin_endpoint(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "swarm-hive/scripts").mkdir(parents=True)
            (root / "swarm-hive/scripts/hive.py").write_text("# stub\n")
            (root / "extra").mkdir()
            (root / "extra/skill.toml").write_text(
                'id="extra"\n[hive]\npanel="scripts/x.py"\ntitle="扩展"\n')
            panel = {"hive": 1, "panel": "extra", "title": "扩展", "status": "ok",
                     "observed_at": "t", "sections": []}
            self.attach(ctx={"hive_script": str(root / "swarm-hive/scripts/hive.py"),
                             "run": lambda argv, timeout: json.dumps([panel])})
            with self.get("/api/hive/plugin/extra") as r:
                self.assertEqual(json.loads(r.read())["panel"], "extra")
            for path, code in (("/api/hive/plugin/unknown", 404),
                               ("/api/hive/plugin/extra/", 404),
                               ("/api/hive/plugin/../etc", 404)):
                with self.assertRaises(urllib.error.HTTPError) as e:
                    self.get(path)
                self.assertEqual(e.exception.code, code, path)
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.get("/api/hive/plugin/extra", token=False)
            self.assertEqual(e.exception.code, 403)

    def test_demo_mode_endpoint_and_plugin_block(self):
        self.attach(demo=True)
        d = json.loads(self.get("/api/hive").read())
        self.assertEqual(d["mode"], "demo")
        for _ in range(40):     # slow lanes land asynchronously; wait for boards
            if len(d["bees"]) == 8:
                break
            time.sleep(0.05)
            d = json.loads(self.get("/api/hive").read())
        self.assertEqual(len(d["bees"]), 8)
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.get("/api/hive/plugin/demo-board")
        self.assertEqual(e.exception.code, 403)
        self.assertIn("demo mode", e.exception.read().decode())


HIVE_UI_HARNESS = r"""'use strict';
// Minimal DOM + fetch stubs so index.html's <script> runs under plain node.
const fs = require('fs'), assert = require('assert');
const src = fs.readFileSync(process.argv[2], 'utf8').split('<script>')[1].split('</script>')[0];
function _detachedFocus(node) {
  for (let n = global.document && global.document.activeElement; n; n = n.parent)
    if (n === node) { global.document.activeElement = global.document.body; return; }
}
function el(tag) {
  const e = {
    tag, children: [], attrs: {}, hidden: false, disabled: false, _text: '', parent: null,
    style: { setProperty() {} },
    set className(v) { this._cls = v; }, get className() { return this._cls || ''; },
    set textContent(v) {
      for (const c of this.children) _detachedFocus(c);
      this._text = v == null ? '' : String(v); this.children = [];
    },
    get textContent() {
      return this.children.length
        ? this.children.map(c => (c && c.textContent) || '').join('') : this._text;
    },
    set innerHTML(v) { this.children = [el('svg')]; }, get innerHTML() { return ''; },
    get firstChild() { return this.children[0]; },
    get lastChild() { return this.children[this.children.length - 1]; },
    _adopt(k) {
      const kid = k && typeof k === 'object' ? k : { textContent: String(k) };
      if (kid.parent) kid.parent.children.splice(kid.parent.children.indexOf(kid), 1);
      kid.parent = e;
      return kid;
    },
    append(...kids) { for (const k of kids) e.children.push(e._adopt(k)); },
    insertBefore(k, ref) {
      const kid = e._adopt(k), i = ref == null ? -1 : e.children.indexOf(ref);
      e.children.splice(i < 0 ? e.children.length : i, 0, kid);
    },
    replaceChildren(...kids) {
      for (const c of e.children) {
        if (c && typeof c === 'object') { _detachedFocus(c); c.parent = null; }
      }
      e.children = []; e.append(...kids);
    },
    remove() {
      _detachedFocus(e);
      if (e.parent) e.parent.children.splice(e.parent.children.indexOf(e), 1);
      e.parent = null;
    },
    setAttribute(k, v) { this.attrs[k] = String(v); },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    focus() { if (!this.disabled) global.document.activeElement = e; },
    scrollIntoView(options) { this.scrollOptions = options; },
    get isConnected() { return e.parent ? e.parent.isConnected : Object.values(ids).includes(e); },
    showModal() { this.open = true; this.querySelectorAll('button, a[href]')[0].focus(); },
    close() { this.open = false; },
    querySelectorAll(selector) {
      const matches = selector === '[data-focus-key]'
        ? c => c.getAttribute?.('data-focus-key') != null
        : c => c.tag === 'button' || (c.tag === 'a' && c.href);
      return this.children.flatMap(c => [
        ...(matches(c) ? [c] : []),
        ...(c.querySelectorAll ? c.querySelectorAll(selector) : []),
      ]);
    },
    addEventListener() {},
  };
  return e;
}
const ids = {};
const _body = el('body');
global.document = {
  createElement: el,
  getElementById: id => (ids[id] = ids[id] || el('div')),
  createTextNode: t => ({ textContent: String(t) }),
  addEventListener() {}, body: _body, activeElement: _body, visibilityState: 'visible',
};
for (const id of ['projects-panel', 'chambers', 'board-strip'])
  document.getElementById('swarm-view').append(document.getElementById(id));
try { global.navigator = {}; } catch {}      // read-only in newer node; copy() is unused
global.requestAnimationFrame = f => f();
global.setInterval = () => 0;
global.clearInterval = () => {};
for (const g of ['recheck', 'summary', 'main', 'bar', 'done']) global[g] = el('div');
let responder = async () => { throw new Error('fetch stub not set'); };
global.fetch = (...a) => responder(...a);
const api = new Function(src + `; return {
  renderProjects, renderGpus, renderDock, calmDockText, renderSecondary, expandPlugin, collapsePlugin,
  pluginDetails, setPayload: v => { lastPayload = v; }, pollHive, hive,
  renderBoards, renderHive, renderChambers, renderFuel,
  setLang, getLang, trData, openDrawer, openBlockDrawer, closeDrawer, view,
  projectsPanel: () => document.getElementById('projects-panel'),
  gpuPanel: () => document.getElementById('gpu-panel'),
  dock: () => document.getElementById('needs-dock'),
  boardStrip: () => document.getElementById('board-strip'),
  chambers: () => document.getElementById('chambers'),
  secondary: () => document.getElementById('secondary-body'),
  pill: () => document.getElementById('live-pill'),
  drawer: () => document.getElementById('bee-drawer'),
};`)();
const calm = { needs_you: [], coverage: { boards: { connected: false } } };
assert.strictEqual(api.getLang(), 'en', 'default language must be English');
api.renderFuel({ vendors: [{ vendor: 'antigravity', windows: [
  { reset_at: '12-04 12:00', observed_at: '2026-12-04T10:11:12Z' },
  {},
] }] });
const fuelMeta = ids['fuel-body'].children[0].children[1].children
  .filter(el => el.className === 'fuel-meta').map(el => el.textContent);
assert.deepStrictEqual(fuelMeta, ['Resets 12-04 12:00 · sampled 10:11:12',
  'Resets unknown · sampled unknown']);
console.log('quota timestamp checks passed');
api.setLang('zh');
api.renderDock({ ...calm, coverage: { ...calm.coverage, panes: { connected: true } },
                 sources: { fleet: { status: 'ok' } } });
assert.match(api.dock().textContent, /无阻塞/);
assert.match(api.dock().textContent, /看板未接入/);
for (const st of ['unavailable', 'error', 'stale']) {
  api.renderDock({ ...calm,
                   coverage: { ...calm.coverage, panes: { connected: st === 'stale' } },
                   sources: { fleet: { status: st } } });
  assert.match(api.dock().textContent, /窗格未接入/, st);
  assert.doesNotMatch(api.dock().textContent, /无阻塞/, st);
}
api.renderDock({ ...calm, coverage: { ...calm.coverage, panes: { connected: false } },
                 sources: { fleet: { status: 'collecting' } } });
assert.match(api.dock().textContent, /窗格采集中/);
api.renderDock(calm);                                   // no coverage/sources at all
assert.match(api.dock().textContent, /窗格未接入/);
api.renderDock({ needs_you: [{ id: 'n', reason: '等你', pane: 'w1:p1' }],
                 coverage: { panes: { connected: true } },
                 sources: { fleet: { status: 'ok' } } });
assert.match(api.dock().className, /dock-alert/);
assert.match(api.dock().textContent, /等你/);
console.log('dock checks passed');
// calmDockText honors panes x boards: 均无阻塞 only when BOTH sides are clean.
const hasHref = (root, url) => {
  let hit = false;
  (function w(n) {
    if (!n || typeof n !== 'object') return;
    if (n.href === url || (n.attrs && n.attrs.href === url)) hit = true;
    (n.children || []).forEach(w);
  })(root);
  return hit;
};
const hrefWith = (root, pre) => {
  let hit = false;
  (function w(n) {
    if (!n || typeof n !== 'object') return;
    if (typeof n.href === 'string' && n.href.startsWith(pre)) hit = true;
    (n.children || []).forEach(w);
  })(root);
  return hit;
};
const bothOk = { needs_you: [],
                 sources: { fleet: { status: 'ok' }, boards: { status: 'ok' } },
                 coverage: { panes: { connected: true },
                             boards: { connected: true, partial: false,
                                       configured: true } } };
api.renderDock(bothOk);
assert.match(api.dock().textContent, /均无阻塞/);
for (const [cov, src, re] of [
  [{ connected: true, partial: true, configured: true }, { status: 'ok' }, /部分看板不可达/],
  [{ connected: false, configured: true }, { status: 'error' }, /看板不可达/],
  [{ connected: false, configured: true }, { status: 'collecting' }, /看板采集中/],
  [{ connected: false, configured: false }, { status: 'ok' }, /看板未接入/],
]) {
  api.renderDock({ needs_you: [], sources: { fleet: { status: 'ok' }, boards: src },
                   coverage: { panes: { connected: true }, boards: cov } });
  assert.match(api.dock().textContent, re);
  assert.doesNotMatch(api.dock().textContent, /均无阻塞/);
}
// a stale boards source never claims clear — even if a kept payload still
// looks connected — and the dock names the failure honestly.
api.renderDock({ needs_you: [],
                 sources: { fleet: { status: 'ok' }, boards: { status: 'stale' } },
                 coverage: { panes: { connected: true },
                             boards: { connected: false, configured: true,
                                       partial: false } } });
assert.match(api.dock().textContent, /看板不可达/);
assert.doesNotMatch(api.dock().textContent, /均无阻塞/);
api.renderDock({ needs_you: [],
                 sources: { fleet: { status: 'ok' }, boards: { status: 'stale' } },
                 coverage: { panes: { connected: true },
                             boards: { connected: true, partial: false,
                                       configured: true } } });
assert.doesNotMatch(api.dock().textContent, /均无阻塞/);
api.renderDock({ ...bothOk, coverage: { ...bothOk.coverage, panes: { connected: false } },
                 sources: { fleet: { status: 'unavailable' } } });
assert.match(api.dock().textContent, /窗格未接入/);
assert.doesNotMatch(api.dock().textContent, /均无阻塞/);
// board needs-you card: gate pill, board + #key, reason, http link only.
api.renderDock({ needs_you: [
    { id: 'bn1', source: 'board', board: 'acme/swarm#7', block_key: '3',
      title: '块 3 标题', gate: 'merge', reason: '等你拍板',
      url: 'https://example.invalid/c/1', observed_at: 't', generation: 1 }],
  coverage: bothOk.coverage, sources: bothOk.sources });
assert.match(api.dock().className, /dock-alert/);
assert.match(api.dock().textContent, /看板 · 硬闸 merge/);
assert.match(api.dock().textContent, /等你拍板/);
assert.match(api.dock().textContent, /acme\/swarm#7 · #3 · 块 3 标题/);
assert.ok(hasHref(api.dock(), 'https://example.invalid/c/1'),
          'board need must render its GitHub link');
api.renderDock({ needs_you: [
    { id: 'bn2', source: 'board', board: 'acme/swarm#7', block_key: '3',
      gate: 'merge', reason: 'r', url: 'javascript:alert(1)', observed_at: 't' }],
  coverage: bothOk.coverage, sources: bothOk.sources });
assert.ok(!hrefWith(api.dock(), 'javascript:'),
          'a non-http need URL must never become a link');
// board strip: progress counter, state pills, error board, empty clears.
api.renderBoards({ boards: [
  { board: 'acme/swarm#7', url: 'https://example.invalid/b/7', title: '冲刺看板',
    status: 'ok', reason: '', summary: { total: 3, done: 1 }, blocks: [
      { key: '1', state: 'done', generation: 1 },
      { key: '2', state: 'working', generation: 1 },
      { key: '3', state: 'blocked', generation: 1, blocked_gate: 'merge' } ] },
  { board: 'acme/swarm#9', url: 'https://example.invalid/b/9', title: '坏看板',
    status: 'error', reason: '8 秒内没读完', summary: { total: 0, done: 0 }, blocks: [] },
] });
assert.match(api.boardStrip().textContent, /看板进度/);
assert.match(api.boardStrip().textContent, /1 \/ 3/);
assert.match(api.boardStrip().textContent, /✓ s1/);
assert.match(api.boardStrip().textContent, /! s3/);
assert.match(api.boardStrip().textContent, /看板不可达 · 8 秒内没读完/);
api.renderBoards({ boards: [] });
assert.strictEqual(api.boardStrip().textContent, '');
console.log('board checks passed');
// chamber keyed patching: a re-render reuses the same card node (so a 3 s poll
// never restarts the wing flutter) and only patches text; a chamber move or a
// vanished bee is the only thing that builds/detaches a node.
const tb = (id, over = {}) => ({ id, name: 'bee-' + id, kind: 'claude',
  status: 'working', zone: 'working', fresh: true, source: 'fleet',
  observed_at: '00:00:00', ...over });
const gridOf = sec => api.chambers().children[sec].children[1];
api.renderChambers({ bees: [tb('w1'), tb('w2')] });
const w1card = gridOf(0).children[0], w2card = gridOf(0).children[1];
assert.match(w1card.className, /bee-live/, 'fresh working bee must flutter');
api.renderChambers({ bees: [tb('w1', { observed_at: '00:00:03' }), tb('w2')] });
assert.strictEqual(gridOf(0).children[0], w1card,
                   'same id + chamber must keep its card node');
assert.strictEqual(gridOf(0).children[1], w2card);
assert.match(w1card.textContent, /00:00:03/, 'text patches in place');
api.renderChambers({ bees: [
  tb('w1', { zone: 'resting', status: 'sleeping', fresh: false }), tb('w2')] });
const w1rest = gridOf(1).children[0];
assert.notStrictEqual(w1rest, w1card, 'a chamber move builds a fresh card');
assert.doesNotMatch(w1rest.className, /bee-live/, 'a resting bee never flutters');
assert.strictEqual(gridOf(0).children.length, 1);
assert.strictEqual(gridOf(0).children[0], w2card, 'the kept bee keeps its node');
api.renderChambers({ bees: [tb('w2')] });
assert.strictEqual(gridOf(0).children.length, 1);
assert.strictEqual(gridOf(0).children[0], w2card);
api.renderChambers({ bees: [] });
assert.match(api.chambers().textContent, /蜂巢暂时是空的/);
// decoration toggles in place: crown and Zzz land/lift on the kept card node,
// without touching the static body+wings subtree.
const mounted = (c, n) => (n.parentNode || n.parent) === c._deco.svg;
api.renderChambers({ bees: [tb('w3'), tb('w2')] });
const w3c = gridOf(0).children[0], w2n = gridOf(0).children[1];
assert.ok(!mounted(w2n, w2n._deco.crown), 'a plain worker carries no crown');
api.renderChambers({ bees: [tb('w3'), tb('w2', { role: 'coordinator' })] });
assert.strictEqual(gridOf(0).children[0], w2n,
                   'promotion keeps the node and leads its chamber');
assert.ok(mounted(w2n, w2n._deco.crown), 'promotion lands the crown in place');
api.renderChambers({ bees: [tb('w3'), tb('w2')] });
assert.strictEqual(gridOf(0).children[0], w3c);
assert.ok(!mounted(w2n, w2n._deco.crown), 'demotion lifts the crown');
api.renderChambers({ bees: [
  tb('w2', { zone: 'resting', status: 'sleeping', fresh: false }), tb('w3')] });
const rest = gridOf(1).children[0];
assert.ok(mounted(rest, rest._deco.sleep), 'a sleeping bee carries Zzz');
api.renderChambers({ bees: [
  tb('w2', { zone: 'resting', status: 'recorded', fresh: false }), tb('w3')] });
assert.strictEqual(gridOf(1).children[0], rest, 'same id + chamber keeps the node');
assert.ok(!mounted(rest, rest._deco.sleep), 'waking lifts Zzz in place');
// evict-before-reorder: a surviving card is never re-inserted when a sibling
// leaves the chamber (a DOM move would restart its flutter keyframes).
api.renderChambers({ bees: [tb('w3'), tb('w2')] });
const wg = gridOf(0), keep = wg.children[1];
let moves = 0;
const origIB = wg.insertBefore.bind(wg);
wg.insertBefore = (k, ref) => { moves++; return origIB(k, ref); };
api.renderChambers({ bees: [tb('w2')] });
assert.strictEqual(moves, 0, 'a kept card must not move when a sibling leaves');
assert.strictEqual(wg.children.length, 1);
assert.strictEqual(wg.children[0], keep);
console.log('chamber checks passed');
// Keyboard activation, modal focus, and restoration to a bee that moved on a poll.
api.hive.on = true;
api.view('swarm');
api.hive.on = false;
assert.match(fs.readFileSync(process.argv[2], 'utf8'), /<dialog id="bee-drawer"[^>]*role="dialog" aria-modal="true" aria-labelledby="bee-drawer-title"/);
const detail = tb('detail', { labels: {}, mode: 'headless', deliverable_url: 'https://example.invalid/pr' });
api.renderChambers({ bees: [detail, tb('another')] });
const [trigger, other] = gridOf(0).children, drawer = api.drawer();
const key = (target, key, shiftKey = false) => {
  let prevented = false;
  target.onkeydown({ key, shiftKey, preventDefault: () => { prevented = true; } });
  return prevented;
};
assert.strictEqual(trigger.getAttribute('role'), 'button');
assert.strictEqual(trigger.getAttribute('aria-label'), 'bee-detail');
const status = trigger.firstChild.lastChild.lastChild;
assert.ok(status.id, 'the visible status needs an ID');
assert.strictEqual(trigger.getAttribute('aria-describedby'), status.id);
assert.notStrictEqual(other.getAttribute('aria-describedby'), status.id);
assert.strictEqual(status.textContent, 'working · headless');
api.renderChambers({ bees: [{ ...detail, mode: 'interactive' }, tb('another')] });
assert.strictEqual(trigger.getAttribute('aria-describedby'), status.id);
assert.strictEqual(status.textContent, 'working · interactive');
assert.strictEqual(trigger.tabIndex, 0);
trigger.focus();
assert.ok(key(trigger, ' '), 'Space must prevent scrolling');
assert.ok(drawer.open, 'Space must open the drawer');
assert.doesNotMatch(drawer.textContent, /标签/);
const [close, link] = drawer.querySelectorAll('button, a[href]');
assert.strictEqual(drawer.firstChild.firstChild.id, 'bee-drawer-title');
assert.strictEqual(document.activeElement, close);
assert.strictEqual(link.textContent, '打开链接 ↗');
assert.ok(key(drawer, 'Tab', true), 'Shift+Tab must wrap to the final link');
assert.strictEqual(document.activeElement, link);
assert.ok(key(drawer, 'Tab'), 'Tab must wrap to Close from the final link');
assert.strictEqual(document.activeElement, close);
api.renderChambers({ bees: [{ ...detail, zone: 'attention' }] });
drawer.oncancel({ preventDefault() {} });
assert.ok(!drawer.open);
const movedTrigger = gridOf(0).children[0];
assert.notStrictEqual(trigger, movedTrigger);
assert.strictEqual(document.activeElement, movedTrigger);
api.renderChambers({ bees: [{ ...detail, labels: { team: 'UI' }, deliverable_url: '' }] });
const relabelledTrigger = gridOf(0).children[0];
key(relabelledTrigger, 'Enter');
assert.ok(drawer.open, 'Enter must open the drawer');
assert.match(drawer.textContent, /标签team: UI/);
assert.ok(key(drawer, 'Tab'), 'a drawer without links must keep focus on Close');
drawer.querySelectorAll('button, a[href]')[0].onclick();
assert.strictEqual(document.activeElement, relabelledTrigger);
const boards = ['acme/swarm#7', 'acme/swarm#9'].map(board =>
  ({ board, status: 'ok', blocks: [{ key: '3', state: 'working' }] }));
const boardPill = i => api.boardStrip().firstChild.children[1].children[i].lastChild.firstChild;
api.renderBoards({ boards });
const pillOpener = boardPill(0);
pillOpener.focus();
pillOpener.onclick();
api.renderBoards({ boards: [...boards].reverse() });
assert.strictEqual(pillOpener.isConnected, false);
drawer.oncancel({ preventDefault() {} });
assert.strictEqual(document.activeElement, boardPill(1), 'restore the block pill from the original board');
console.log('drawer keyboard checks passed');
(async () => {
  const payload = { mode: 'live', config: { status: 'ok', sections: [] },
                    plugins: [{ id: 'extra', title: 'P', status: 'ok',
                                observed_at: 't', section_count: 1 }] };
  api.setPayload(payload);
  responder = async () => ({ ok: true, status: 200, json: async () => (
    { panel: 'extra', title: 'P',
      sections: [{ heading: 'h', columns: ['c'], rows: [['rowval']] }] }) });
  await api.expandPlugin('extra');
  assert.strictEqual(api.pluginDetails.get('extra').state, 'ok');
  api.renderSecondary(payload);
  assert.match(api.secondary().textContent, /收起/);          // collapse button
  assert.match(api.secondary().textContent, /rowval/);
  api.renderSecondary(payload);                 // a 3 s poll must not wipe the detail
  assert.match(api.secondary().textContent, /rowval/);
  api.collapsePlugin('extra');
  assert.doesNotMatch(api.secondary().textContent, /rowval/);
  assert.match(api.secondary().textContent, /展开详情/);
  responder = async () => ({ ok: false, status: 502, json: async () => ({ error: 'boom' }) });
  await api.expandPlugin('extra');
  assert.strictEqual(api.pluginDetails.get('extra').state, 'error');
  api.renderSecondary(payload);
  assert.match(api.secondary().textContent, /boom/);
  api.renderSecondary({ ...payload, mode: 'demo' });
  assert.match(api.secondary().textContent, /演示中不可展开/);
  console.log('plugin checks passed');
  // pollHive: the in-flight guard merges concurrent polls; a 304 keeps COLLECTING.
  api.setPayload({ ...payload, collecting: ['quota'] });
  let calls = 0, release;
  responder = () => { calls++; return new Promise(res => { release = res; }); };
  const p1 = api.pollHive(), p2 = api.pollHive();
  assert.strictEqual(calls, 1, 'overlapping polls must share one fetch');
  release({ status: 304 });
  await Promise.all([p1, p2]);
  assert.strictEqual(api.pill().textContent, 'COLLECTING…');
  api.setPayload(payload);                        // nothing collecting any more
  responder = async () => ({ status: 304 });
  await api.pollHive();
  assert.strictEqual(api.pill().textContent, 'LIVE · 3s');
  responder = async () => ({ ok: true, status: 200,
    json: async () => { throw new Error('bad json'); } });
  await api.pollHive();                           // malformed 200 must not crash
  assert.strictEqual(api.pill().textContent, 'PAUSED');
  responder = async () => ({ ok: true, status: 200,
    json: async () => ({ ...payload, collecting: [], etag: '"e2"' }) });
  api.hive.etag = '"e1"';
  await api.pollHive();
  assert.strictEqual(api.hive.etag, '"e2"');
  assert.strictEqual(api.pill().textContent, 'LIVE · 3s');
  console.log('polling checks passed');
  // i18n checks: EN default has zero CJK across the full demo cockpit + all drawers,
  // switching EN <-> ZH updates chambers & open drawer in place, and prototype keys never leak.
  api.setLang('en');
  assert.strictEqual(api.trData('toString'), 'toString');
  assert.strictEqual(api.trData('__proto__'), '__proto__');
  assert.strictEqual(api.trData('constructor'), 'constructor');
  const demoHtml = fs.readFileSync(process.argv[3], 'utf8');
  const demoMatch = demoHtml.match(/const DEMO_JSON = (\{.*?\});<\/script>/s);
  assert.ok(demoMatch, 'docs/demo/index.html must embed DEMO_JSON');
  const demo = JSON.parse(demoMatch[1]);
  api.setPayload(demo);
  api.renderHive(demo);
  const cjk = /[\u4e00-\u9fff]/;
  const checkIds = ['projects-panel', 'needs-dock', 'pulse-body', 'fuel-body', 'model-pool-body',
    'board-strip', 'chambers', 'secondary-body', 'coverage-note', 'hive-mode',
    'breadcrumb', 'page-title', 'page-lead', 'footer-note', 'hive-h2-txt'];
  for (const id of checkIds) {
    const txt = (ids[id] && ids[id].textContent) || '';
    assert.ok(!cjk.test(txt), `EN demo leaked CJK in #${id}: ${txt}`);
  }
  if (demo.projects && demo.projects.status === 'ok') {
    assert.match(api.projectsPanel().textContent, /Project status/);
  }
  if (demo.todo && demo.todo.status === 'ok' && demo.todo.url) {
    assert.match(api.projectsPanel().textContent, /Boss to-do/);
  }
  assert.match(api.dock().textContent, /bees need you/);
  assert.match(api.chambers().textContent, /Working/);
  assert.match(api.boardStrip().textContent, /Boards/);
  for (const b of demo.bees || []) {
    api.openDrawer(b);
    assert.ok(!cjk.test(api.drawer().textContent),
      `EN bee drawer leaked CJK for ${b.id}: ${api.drawer().textContent}`);
  }
  for (const brd of demo.boards || []) {
    for (const blk of brd.blocks || []) {
      api.openBlockDrawer(brd, blk);
      assert.ok(!cjk.test(api.drawer().textContent),
        `EN block drawer leaked CJK for ${blk.key}: ${api.drawer().textContent}`);
    }
  }
  api.setLang('zh');
  if (demo.projects && demo.projects.status === 'ok') {
    assert.match(api.projectsPanel().textContent, /项目状态/);
  }
  if (demo.todo && demo.todo.status === 'ok' && demo.todo.url) {
    assert.match(api.projectsPanel().textContent, /老板待办/);
  }
  assert.match(api.dock().textContent, /只蜜蜂等你/);
  assert.match(api.chambers().textContent, /工作中/);
  assert.match(api.drawer().textContent, /✕ 关闭/);
  api.setLang('en');
  assert.ok(!cjk.test(api.drawer().textContent), 'switching back to EN clears open drawer CJK');
  api.closeDrawer();
  console.log('i18n checks passed');

  // Focus survival & unchanged-section skip across 200 polls (e.g. gate load/IO ticks).
  const findAll = (root, pred, out = []) => {
    if (!root || typeof root !== 'object') return out;
    if (pred(root)) out.push(root);
    for (const c of root.children || []) findAll(c, pred, out);
    return out;
  };
  const hasCls = (n, cls) => typeof n.className === 'string' && n.className.split(/\s+/).includes(cls);
  const fullPayload = (over = {}) => ({
    mode: 'live',
    etag: over.etag || '"f1"',
    collecting: [],
    gate: { load: 1.2, limit: 8, io_avg10: 0.5, io_max: 30, verdict: 'ok', ...(over.gate || {}) },
    quota: over.quota || {
      status: 'ok',
      vendors: [{ vendor: 'claude', status: 'ok', windows: [{ name: '5h', pct: 80, remaining_text: '80%' }] }],
    },
    model_pool: over.model_pool || {
      status: 'ok', source: 'builtin', floors: { r5h: 5, r7d: 5 },
      active: [{ id: 'claude_main', label: 'Claude', vendor: 'claude', family: 'claude',
                 model: 'claude-opus', roles: ['worker'], enabled: true,
                 url: 'https://claude.ai/settings/usage' }],
      unused: [],
    },
    projects: over.projects || {
      status: 'ok', configured: true, source: 'issue',
      issue_url: 'https://example.invalid/overview/1',
      projects: [
        { id: 'alpha', name: 'Alpha', state: 'active', summary: 'Running fine',
          updated_at: '2026-12-04', url: 'https://example.invalid/p/alpha' },
      ],
    },
    todo: over.todo || { status: 'ok', configured: true, count: 2,
      url: 'https://example.invalid/todo/183' },
    needs_you: over.needs_you || [
      { id: 'bn-f1', source: 'board', board: 'acme/swarm#7', block_key: '3',
        title: 'Block 3', gate: 'merge', reason: 'Needs decision',
        url: 'https://example.invalid/c/3', observed_at: '2026-12-04T08:00:00Z' },
    ],
    boards: over.boards || [
      { board: 'acme/swarm#7', url: 'https://example.invalid/b/7', title: 'Sprint board',
        status: 'ok', reason: '', summary: { total: 2, done: 1 }, blocks: [
          { key: '1', state: 'done', generation: 1 },
          { key: '2', state: 'blocked', generation: 1, blocked_gate: 'merge' },
        ] },
    ],
    bees: [],
    config: { status: 'ok', sections: [] },
    plugins: over.plugins || [{ id: 'extra', title: 'P', status: 'ok', observed_at: 't', section_count: 1 }],
    coverage: bothOk.coverage,
    sources: bothOk.sources,
  });
  const countReplace = node => {
    let n = 0;
    const orig = node.replaceChildren.bind(node);
    node.replaceChildren = (...a) => { n++; return orig(...a); };
    return { get: () => n };
  };
  let nextResp = fullPayload({ etag: '"f1"' });
  responder = async () => ({ ok: true, status: 200, json: async () => nextResp });
  await api.pollHive();

  const projEl = api.projectsPanel();
  const dockEl = api.dock();
  const mpBody = document.getElementById('model-pool-body');
  const boardEl = api.boardStrip();
  const secEl = api.secondary();
  const rcProj = countReplace(projEl);
  const rcDock = countReplace(dockEl);
  const rcMp = countReplace(mpBody);
  const rcBoard = countReplace(boardEl);
  const rcSec = countReplace(secEl);

  const todoLink = findAll(projEl, n => hasCls(n, 'todo-link'))[0];
  const nyLink = findAll(dockEl, n => hasCls(n, 'ny-link'))[0];
  const mpOpen = findAll(mpBody, n => hasCls(n, 'mp-open'))[0];
  const bpill = findAll(boardEl, n => hasCls(n, 'bpill'))[1];
  const plugBtn = findAll(secEl, n => n.tag === 'button')[0];
  assert.ok(todoLink && nyLink && mpOpen && bpill && plugBtn, 'all interactive targets must render');

  // Poll 200 where only gate.load/io_avg10 changed: unchanged sections must not rebuild,
  // and focus must stay on the exact same DOM node.
  for (const [label, target, loadVal] of [
    ['.todo-link', todoLink, 1.5],
    ['.ny-link', nyLink, 1.8],
    ['.mp-open', mpOpen, 2.1],
    ['.bpill', bpill, 2.4],
    ['secondary plugin button', plugBtn, 2.7],
  ]) {
    target.focus();
    assert.strictEqual(document.activeElement, target);
    nextResp = fullPayload({ etag: '"f-' + loadVal + '"', gate: { load: loadVal, io_avg10: 1.2 } });
    await api.pollHive();
    assert.strictEqual(document.activeElement, target,
      label + ' must keep focus across a 200 poll when its section did not change');
  }
  assert.strictEqual(rcProj.get(), 0, 'renderProjects must not rebuild when projects/todo are unchanged');
  assert.strictEqual(rcDock.get(), 0, 'renderDock must not rebuild when needs_you is unchanged');
  assert.strictEqual(rcMp.get(), 0, 'renderModelPool must not rebuild when model_pool/quota state is unchanged');
  assert.strictEqual(rcBoard.get(), 0, 'renderBoards must not rebuild when boards are unchanged');
  assert.strictEqual(rcSec.get(), 0, 'renderSecondary must not rebuild when config/plugins are unchanged');

  // When a section DOES change, it re-renders and restores focus to the matching control.
  bpill.focus();
  nextResp = fullPayload({
    etag: '"f-board-chg"',
    boards: [{ board: 'acme/swarm#7', url: 'https://example.invalid/b/7', title: 'Sprint board',
      status: 'ok', reason: '', summary: { total: 2, done: 2 }, blocks: [
        { key: '1', state: 'done', generation: 1 },
        { key: '2', state: 'working', generation: 2 },
      ] }],
  });
  await api.pollHive();
  assert.strictEqual(rcBoard.get(), 1, 'renderBoards must rebuild when boards change');
  assert.notStrictEqual(document.activeElement, document.body, 'focus must not drop to body when board updates');
  assert.match(document.activeElement.textContent, /s2/, 'focus must stay on block s2 pill');

  const mpOpenNow = findAll(mpBody, n => hasCls(n, 'mp-open'))[0];
  mpOpenNow.focus();
  nextResp = fullPayload({
    etag: '"f-mp-chg"',
    quota: { status: 'ok', vendors: [{ vendor: 'claude', status: 'ok',
      windows: [{ name: '5h', pct: 45, remaining_text: '45%' }] }] },
  });
  await api.pollHive();
  assert.strictEqual(rcMp.get(), 1, 'renderModelPool must rebuild when pool quota state changes');
  assert.notStrictEqual(document.activeElement, document.body, 'focus must not drop to body when model pool updates');
  assert.ok(hasCls(document.activeElement, 'mp-open'), 'focus must stay on .mp-open link');

  const nyLinkNow = findAll(dockEl, n => hasCls(n, 'ny-link'))[0];
  nyLinkNow.focus();
  nextResp = fullPayload({
    etag: '"f-ny-chg"',
    needs_you: [
      { id: 'bn-f1', source: 'board', board: 'acme/swarm#7', block_key: '3',
        title: 'Block 3', gate: 'merge', reason: 'Needs decision',
        url: 'https://example.invalid/c/3', observed_at: '2026-12-04T08:00:05Z' },
    ],
  });
  await api.pollHive();
  assert.strictEqual(rcDock.get(), 1, 'renderDock must rebuild when needs_you changes');
  assert.notStrictEqual(document.activeElement, document.body, 'focus must not drop to body when dock updates');
  assert.ok(hasCls(document.activeElement, 'ny-link'), 'focus must stay on .ny-link');

  // Duplicate slot keys on a board or duplicate/truncated model pool ids must keep focus on the 2nd item.
  nextResp = fullPayload({
    etag: '"f-dup1"',
    boards: [{ board: 'acme/swarm#7', url: 'https://example.invalid/b/7', title: 'Sprint board',
      status: 'ok', reason: '', summary: { total: 2, done: 1 }, blocks: [
        { key: '3', state: 'done', title: 'Old slot 3', generation: 1 },
        { key: '3', state: 'working', title: 'New slot 3', generation: 2 },
      ] }],
    model_pool: {
      status: 'ok', source: 'builtin', floors: { r5h: 5, r7d: 5 },
      active: [
        { id: 'same_truncated_id', label: 'Pool A', vendor: 'claude', family: 'claude',
          model: 'm1', roles: ['worker'], enabled: true, url: 'https://example.invalid/a' },
        { id: 'same_truncated_id', label: 'Pool B', vendor: 'claude', family: 'claude',
          model: 'm2', roles: ['scout'], enabled: true, url: 'https://example.invalid/b' },
      ],
      unused: [],
    },
  });
  await api.pollHive();
  const dupPills = findAll(boardEl, n => hasCls(n, 'bpill'));
  dupPills[1].focus();
  nextResp = fullPayload({
    etag: '"f-dup2"',
    boards: [{ board: 'acme/swarm#7', url: 'https://example.invalid/b/7', title: 'Sprint board',
      status: 'ok', reason: '', summary: { total: 2, done: 1 }, blocks: [
        { key: '3', state: 'done', title: 'Old slot 3', generation: 1 },
        { key: '3', state: 'delivered', title: 'New slot 3', generation: 2 },
      ] }],
    model_pool: nextResp.model_pool,
  });
  await api.pollHive();
  assert.match(document.activeElement.title, /New slot 3/, 'duplicate board slot keys must keep focus on 2nd pill');

  const dupPools = findAll(mpBody, n => hasCls(n, 'mp-open'));
  dupPools[1].focus();
  nextResp = fullPayload({
    etag: '"f-dup3"',
    boards: nextResp.boards,
    model_pool: nextResp.model_pool,
    quota: { status: 'ok', vendors: [{ vendor: 'claude', status: 'ok',
      windows: [{ name: '5h', pct: 30, remaining_text: '30%' }] }] },
  });
  await api.pollHive();
  assert.strictEqual(document.activeElement.href, 'https://example.invalid/b',
    'duplicate model pool ids must keep focus on 2nd link');

  const projects = ['alpha', 'beta', 'gamma'].map(id => ({
    id, name: id, url: 'https://example.invalid/p/' + id,
  }));
  const projectLinks = () => findAll(projEl, n => n.tag === 'a' && hasCls(n, 'proj-name'));
  const pollProjects = async rows => {
    nextResp = fullPayload({ projects: { status: 'ok', projects: rows } });
    await api.pollHive();
  };
  await pollProjects(projects);
  projectLinks()[1].focus();
  await pollProjects([projects[0], { ...projects[1], summary: 'Updated' }, projects[2]]);
  assert.strictEqual(document.activeElement, projectLinks()[1],
    'a project link that remains must regain focus after a rebuild');
  assert.strictEqual(document.activeElement.scrollOptions, undefined,
    'restoring focus to the same project must not scroll');
  await pollProjects([projects[0], projects[2]]);
  assert.strictEqual(document.activeElement, projectLinks()[1],
    'removing a focused project must move focus to the next project link');
  assert.strictEqual(document.activeElement.scrollOptions?.block, 'nearest',
    'a replacement project link must be brought into view');
  await pollProjects([projects[0]]);
  assert.strictEqual(document.activeElement, projectLinks()[0],
    'removing the last focused project must move focus to the previous project link');
  await pollProjects([{ id: 'nolink', name: 'Not a link' }]);
  assert.strictEqual(document.activeElement, projEl,
    'when no project links remain, focus must stay on the Project Status section');
  assert.strictEqual(projEl.scrollOptions?.block, 'nearest');
  nextResp = fullPayload({ projects: { status: 'unconfigured' }, todo: { status: 'unconfigured' } });
  await api.pollHive();
  assert.strictEqual(document.activeElement, document.getElementById('hive-refresh'),
    'when the panel itself hides, focus must stay in the Hive');
  assert.strictEqual(document.activeElement.scrollOptions?.block, 'nearest');

  // Language switch must still re-render cached sections in the new language.
  api.setLang('zh');
  assert.match(dockEl.textContent, /打开 GitHub ↗/);
  api.setLang('en');
  assert.match(dockEl.textContent, /Open GitHub ↗/);

  console.log('focus checks passed');

  // A mode-only change must update both strips even when their data is unchanged.
  const strips = {
    ...fullPayload(),
    gpus: { configured: true, status: 'ok', hosts: [] },
  };
  const consolePill = document.getElementById('console-pill');
  const badges = () => [api.projectsPanel(), api.gpuPanel()]
    .map(panel => findAll(panel, n => hasCls(n, 'pill') && hasCls(n, 'demo')).map(n => n.textContent));
  const pollMode = async mode => {
    responder = async () => ({ ok: true, status: 200, json: async () => ({ ...strips, mode }) });
    await api.pollHive();
  };
  await pollMode('live');
  assert.deepStrictEqual(badges(), [[], []]);
  assert.strictEqual(consolePill.textContent, 'LOCAL CONSOLE');
  await pollMode('demo');
  assert.deepStrictEqual(badges(), [['Demo'], ['Demo']]);
  assert.strictEqual(consolePill.textContent, 'DEMO');
  assert.ok(hasCls(consolePill, 'demo'));
  api.setLang('zh');
  assert.deepStrictEqual(badges(), [['演示'], ['演示']]);
  assert.strictEqual(consolePill.textContent, '演示');
  api.setLang('en');
  await pollMode('live');
  assert.deepStrictEqual(badges(), [[], []]);
  assert.strictEqual(consolePill.textContent, 'LOCAL CONSOLE');
  assert.ok(!hasCls(consolePill, 'demo'));
  console.log('demo status strip checks passed');
})().catch(e => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "node needed for the DOM-stub harness")
class HiveUiTest(unittest.TestCase):
    def run_ui(self, check):
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(HIVE_UI_HARNESS)
            out = subprocess.run(["node", str(harness), str(REPO / "index.html"),
                                  str(REPO / "docs" / "demo" / "index.html")],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(check, out.stdout)

    def test_dock_text_follows_fleet_coverage(self):
        self.run_ui("dock checks passed")

    def test_board_dock_and_strip(self):
        self.run_ui("board checks passed")

    def test_chamber_cards_patch_in_place(self):
        self.run_ui("chamber checks passed")

    def test_quota_uses_short_sample_times(self):
        self.run_ui("quota timestamp checks passed")

    def test_drawer_keyboard_and_labels(self):
        self.run_ui("drawer keyboard checks passed")

    def test_plugin_expansion_survives_re_renders(self):
        self.run_ui("plugin checks passed")

    def test_poll_guards_and_collecting_indicator(self):
        self.run_ui("polling checks passed")

    def test_i18n_en_default_and_demo_zero_cjk(self):
        self.run_ui("i18n checks passed")

    def test_focus_and_unchanged_sections_survive_poll(self):
        self.run_ui("focus checks passed")

    def test_demo_status_strips_and_console_pill_are_labeled(self):
        self.run_ui("demo status strip checks passed")


if __name__ == "__main__":
    unittest.main()
