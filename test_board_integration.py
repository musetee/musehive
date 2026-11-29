"""Cross-source board integration tests for hive.py — the 12 pre-labeled
synthetic scenarios of the W3 board work, run with
`python3 -m unittest test_board_integration.py`.

Every board read is faked through ctx["run"] returning a board_fold.py --json
payload; the only real filesystem object is a stub script path so discovery has
something to find. No test touches ~ or the network.

Acceptance targets: 漏报 0 (no missed human-action items), 虚报 0 (no false
active/ready reports), 误关联 0 (no false bee merges).
"""
import json
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import hive

NOW = datetime.now().astimezone().isoformat(timespec="seconds")
OLD = (datetime.now().astimezone() - timedelta(hours=2)).isoformat(timespec="seconds")


def until(pred, timeout=3.0, step=0.02):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


def block(key="3", state="working", generation=1, corr=None, worker=None, **kw):
    b = {"request_id": f"p1-s{key}", "key": key, "title": f"块 {key} 标题",
         "state": state, "generation": generation, "corr": dict(corr or {}),
         "updated_at": NOW}
    if worker:
        b["worker"] = worker
    b.update(kw)
    return b


def board(name="acme/swarm#7", blocks=None, status="ok", reason="", title="冲刺看板",
          summary=None):
    blocks = blocks or []
    counts = {}
    for b in blocks:
        k = str(b.get("state") or "").replace("-", "_")
        counts[k] = counts.get(k, 0) + 1
    s = {"total": len(blocks), "done": counts.get("done", 0),
         "working": counts.get("working", 0), "blocked": counts.get("blocked", 0)}
    s.update(summary or {})
    return {"board": name, "url": f"https://example.invalid/{name.replace('#', '/')}",
            "title": title, "status": status, "reason": reason, "observed_at": NOW,
            "plan_id": "p1", "summary": s, "blocks": blocks}


def payload(boards=None, needs=None, status="ok", configured=True, reason=None,
            observed=NOW):
    out = {"version": 1, "observed_at": observed, "status": status,
           "configured": configured, "boards": boards or [],
           "needs_you": needs or [], "problems": []}
    if reason:
        out["reason"] = reason
    return out


def need(name="acme/swarm#7", key="3", gate="merge", generation=1, eid="ev-1", **kw):
    n = {"id": f"{name}::{eid}", "source": "board", "board": name,
         "block_key": key, "title": f"块 {key} 标题", "gate": gate,
         "reason": "等你拍板：硬闸", "url": "https://example.invalid/c/1",
         "observed_at": NOW, "generation": generation}
    n.update(kw)
    return n


def fleet_bee(pane="w1:p1", workspace="w1", corr=None, **kw):
    b = {"id": f"pane-{pane}", "name": pane, "kind": "claude", "pane": pane,
         "workspace": workspace, "status": "working", "zone": "working",
         "fresh": True, "source": "fleet", "observed_at": NOW}
    if corr:
        b["corr"] = corr
    b.update(kw)
    return b


class BoardCase(unittest.TestCase):
    """Shared plumbing: a stub board_fold.py path plus a run hook."""

    def ctx(self, td, data, script=True, **kw):
        script_path = Path(td) / "board_fold.py"
        if script:
            script_path.write_text("# test stub\n")
        calls = []

        def run(argv, timeout):
            calls.append(list(argv))
            return json.dumps(data() if callable(data) else data)
        ctx = {"board_fold_script": str(script_path), "run": run,
                   "hive_script": None, "calls": calls}
        ctx.update(kw)
        return ctx

    def board_spec(self, ttl=0.2):
        return {"fn": hive.collect_boards, "ttl": ttl, "pool": "fast"}

    def make(self, specs, ctx):
        c = hive.HiveCache(specs, ctx=ctx)
        self.addCleanup(c.close)
        return c

    def get_until(self, c, pred, timeout=3.0):
        d = c.get()
        end = time.monotonic() + timeout
        while not pred(d) and time.monotonic() < end:
            time.sleep(0.02)
            d = c.get()
        self.assertTrue(pred(d), "payload never reached the expected state")
        return d


class CollectorContractTest(BoardCase):
    """Discovery, run contract, allowlist scrub — plumbing behind the scenarios."""

    def test_script_runs_as_python_json_with_20s_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload([board()], [need()]))
            v = hive.collect_boards(ctx)
            argv = ctx["calls"][0]
            self.assertEqual(argv[1:], [str(Path(td) / "board_fold.py"), "--json"])
            self.assertIn("python", Path(argv[0]).name.lower())
            self.assertEqual(v["status"], "ok")
            self.assertTrue(v["configured"])
            self.assertEqual(len(v["boards"]), 1)
            self.assertEqual(len(v["needs_you"]), 1)

    def test_missing_or_empty_script_hook_is_unavailable(self):
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload(), script=False)
            self.assertRaises(hive.Unavailable, hive.collect_boards, ctx)
            ctx2 = {"board_fold_script": "", "run": ctx["run"]}
            self.assertRaises(hive.Unavailable, hive.collect_boards, ctx2)

    def test_missing_fold_script_coverage_names_the_script(self):
        """board_fold.py missing: a clean 'unavailable' observation, and the
        coverage note names the missing script — not an unconfigured file."""
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload(), script=False)
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(
                c, lambda d: d["sources"]["boards"]["status"] == "unavailable")
            cov = d["coverage"]["boards"]
            self.assertEqual((cov["connected"], cov["configured"]),
                             (False, False))
            self.assertEqual(cov["note"], hive.NOTE_BOARD_UNAVAILABLE)
            self.assertIn("board_fold.py", cov["note"])

    def test_env_override_and_sibling_discovery(self):
        with tempfile.TemporaryDirectory() as td:
            hook = Path(td) / "hooked_board_fold.py"
            hook.write_text("# stub\n")
            with patch.dict("os.environ", {"MUSEHIVE_BOARD_FOLD_SCRIPT": str(hook)}):
                self.assertEqual(hive.board_fold_script({"run": None}), hook)
            sub = Path(td) / "scripts"
            sub.mkdir()
            (sub / "hive.py").write_text("# stub\n")
            sib = sub / "board_fold.py"
            sib.write_text("# stub\n")
            with patch.dict("os.environ", {}, clear=False):
                import os
                os.environ.pop("MUSEHIVE_BOARD_FOLD_SCRIPT", None)
                self.assertEqual(hive.board_fold_script(
                    {"hive_script": str(sub / "hive.py")}), sib)

    def test_home_paths_scrubbed_and_links_validated(self):
        with tempfile.TemporaryDirectory() as td:
            b = board(title="修 /home/alice/secret/notes.txt",
                      reason="读不了 /Users/bob/private",
                      blocks=[block(state="blocked", title="看 /home/alice/x",
                                    blocked_reason="卡在 /home/alice/y")])
            n = need(reason="等 /home/alice/z", url="javascript:alert(1)")
            ctx = self.ctx(td, payload([b], [n]))
            v = hive.collect_boards(ctx)
            blob = json.dumps(v, ensure_ascii=False)
            for leak in ("/home/alice", "/Users/bob", "javascript:"):
                self.assertNotIn(leak, blob)
            self.assertIn("~/secret/notes.txt", v["boards"][0]["title"])
            self.assertIsNone(v["needs_you"][0]["url"])   # never renders javascript:
            self.assertEqual(v["boards"][0]["url"],
                             "https://example.invalid/acme/swarm/7")


class ScenarioTest(BoardCase):
    """The 12 pre-labeled cross-source synthetic scenarios."""

    def test_s01_unconfigured_boards_never_claim_clear(self):
        """Empty/unconfigured boards + no sessions: connected:false and the
        payload never claims there is nothing to do."""
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload(status="empty", configured=False))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "ok")
            cov = d["coverage"]["boards"]
            self.assertEqual((cov["connected"], cov["configured"]), (False, False))
            self.assertIn("未配置", cov["note"])
            self.assertEqual(d["needs_you"], [])
            self.assertEqual(d["boards"], [])
            self.assertNotIn("无待办", json.dumps(d, ensure_ascii=False))
            self.assertFalse(d["coverage"]["panes"]["connected"])

    def test_s02_fleet_down_boards_still_honest(self):
        """No herdr: pane coverage reports unavailable honestly while boards
        still render and still raise their needs."""
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload(
                [board(blocks=[block(state="blocked")])], [need()]),
                which=lambda n: None)
            c = self.make({
                "fleet": {"fn": hive.collect_fleet, "ttl": 60, "pool": "fast"},
                "boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: len(d["boards"]) == 1)
            self.assertFalse(d["coverage"]["panes"]["connected"])
            self.assertEqual(d["sources"]["fleet"]["status"], "unavailable")
            self.assertTrue(d["coverage"]["boards"]["connected"])
            self.assertEqual([n["source"] for n in d["needs_you"]], ["board"])
            self.assertEqual({b["source"] for b in d["bees"]}, {"board"})

    def test_s03_stale_fold_keeps_original_sample_time(self):
        """A failed refresh keeps the last good fold and its ORIGINAL
        observed_at — never forged fresh — and coverage stops claiming the
        boards are connected while the fold is unverified."""
        box = {"fail": False}
        b1 = board()
        b1["observed_at"] = "2026-11-29T10:00:00+00:00"
        with tempfile.TemporaryDirectory() as td:
            script_path = Path(td) / "board_fold.py"
            script_path.write_text("# stub\n")

            def run(argv, timeout):
                if box["fail"]:
                    raise RuntimeError("fold exploded")
                return json.dumps(payload([b1], observed="2026-11-29T10:00:00+00:00"))
            ctx = {"board_fold_script": str(script_path), "run": run}
            c = self.make({"boards": self.board_spec()}, ctx)
            d1 = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "ok")
            stamp = d1["sources"]["boards"]["observed_at"]
            box["fail"] = True
            time.sleep(0.3)
            d2 = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "stale")
            self.assertEqual(d2["sources"]["boards"]["observed_at"], stamp)
            self.assertIn("exploded", d2["sources"]["boards"]["error"])
            self.assertEqual(d2["boards"][0]["observed_at"], "2026-11-29T10:00:00+00:00")
            cov = d2["coverage"]["boards"]
            self.assertEqual((cov["connected"], cov["configured"], cov["partial"]),
                             (False, True, False))
            self.assertEqual(cov["note"], hive.NOTE_BOARD_UNREACHABLE)

    def test_s04_partial_board_error_sibling_ok(self):
        """One unreachable board: status partial, its own error pill data, and
        the healthy sibling still renders blocks and bees."""
        with tempfile.TemporaryDirectory() as td:
            dead = board(name="acme/swarm#9", status="error",
                         reason="8 秒内没读完", blocks=[])
            live = board(blocks=[block(key="5", state="working",
                                       worker={"kind": "codex", "name": "bee-5"})])
            ctx = self.ctx(td, payload([dead, live], status="partial"))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: len(d["boards"]) == 2)
            cov = d["coverage"]["boards"]
            self.assertEqual((cov["connected"], cov["partial"], cov["configured"]),
                             (True, True, True))
            self.assertIn("部分看板不可达", cov["note"])
            dead_out, live_out = d["boards"]
            self.assertEqual(dead_out["status"], "error")
            self.assertIn("没读完", dead_out["reason"])
            self.assertEqual(live_out["blocks"][0]["state"], "working")
            self.assertEqual({b["board"] for b in d["bees"]}, {"acme/swarm#7"})

    def test_s05_lite_machine_local_only(self):
        """Bare Lite machine: local procs + gate only, every optional source
        honestly absent, nothing invented."""
        bee = {"id": "proc-codex-1", "name": "codex #1", "kind": "codex",
               "status": "working", "zone": "working", "fresh": True,
               "source": "local_proc", "observed_at": NOW}
        c = self.make({"local": {"fn": lambda ctx: {"status": "ok", "bees": [bee],
                                                    "gate": {"verdict": "ok"}},
                                 "ttl": 60, "pool": "fast"}}, {})
        d = c.get()
        self.assertEqual([b["id"] for b in d["bees"]], ["proc-codex-1"])
        self.assertEqual(d["gate"]["verdict"], "ok")
        self.assertFalse(d["coverage"]["panes"]["connected"])
        self.assertEqual((d["coverage"]["boards"]["connected"],
                          d["coverage"]["boards"]["configured"]), (False, False))
        self.assertIn("未接入", d["coverage"]["boards"]["note"])
        self.assertEqual(d["needs_you"], [])

    def test_s06_pane_reuse_never_false_merges(self):
        """误关联 0: pane-id reuse — a bare pane match merges only when the
        record is fresh AND workspace/generation do not contradict it."""
        fleet = fleet_bee(pane="w2:p3", workspace="w-new",
                          corr={"pane": "w2:p3", "session": "tok-new"})
        raw = board(blocks=[block(key="9", corr={"pane": "w2:p3",
                                                "workspace": "w-old"},
                                  worker={"kind": "claude", "name": "bee-9"})])
        wrong_ws = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet), dict(wrong_ws)])
        self.assertEqual(len(out), 2, "workspace mismatch must not merge")
        raw = board(blocks=[block(key="9", corr={"pane": "w2:p3"},
                                  updated_at=OLD)])
        stale = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet), dict(stale)])
        self.assertEqual(len(out), 2, "a claim record older than 1h must not merge")
        fleet_g2 = fleet_bee(pane="w2:p3", workspace="w2",
                             corr={"pane": "w2:p3", "session": "tok-g2",
                                   "generation": 2})
        raw = board(blocks=[block(key="9", corr={"pane": "w2:p3",
                                                "workspace": "w2"},
                                  generation=1)])
        old_gen = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet_g2), dict(old_gen)])
        self.assertEqual(len(out), 2, "generation mismatch must not merge")
        raw = board(blocks=[block(key="9", corr={"pane": "w2:p3"},
                                  updated_at=None)])
        no_stamp = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet), dict(no_stamp)])
        self.assertEqual(len(out), 2,
                         "no block updated_at — pane must not merge on a fallback")

    def test_s07_duplicate_events_dedupe_everything(self):
        """Same-generation duplicate event_ids: one need, one bee, never two."""
        with tempfile.TemporaryDirectory() as td:
            blk = block(key="3", state="blocked")
            dupes = [need(eid="ev-1"), need(eid="ev-1")]
            b = board(blocks=[blk, dict(blk)])       # same key folded twice
            ctx = self.ctx(td, payload([b], dupes))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: bool(d["needs_you"]))
            self.assertEqual(len(d["needs_you"]), 1)
            self.assertEqual(len([x for x in d["bees"] if x["source"] == "board"]), 1)

    def test_s08_old_generation_blocked_never_resurfaces(self):
        """虚报 0: a blocked at generation 1 superseded by a generation-2
        claimed/working stays out of needs_you."""
        with tempfile.TemporaryDirectory() as td:
            b = board(blocks=[block(key="3", state="working", generation=2)])
            stale_need = need(key="3", generation=1, eid="ev-old")
            ctx = self.ctx(td, payload([b], [stale_need]))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "ok")
            self.assertEqual(d["needs_you"], [])
            self.assertEqual(d["boards"][0]["blocks"][0]["state"], "working")

    def test_s09_same_generation_resumed_stays_quiet(self):
        """虚报 0: blocked resumed to working at the SAME generation is also
        excluded — state, not only generation, gates the need."""
        with tempfile.TemporaryDirectory() as td:
            b = board(blocks=[block(key="3", state="working", generation=2)])
            resumed = need(key="3", generation=2, eid="ev-resumed")
            ctx = self.ctx(td, payload([b], [resumed]))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "ok")
            self.assertEqual(d["needs_you"], [])

    def test_s10_fleet_and_board_needs_both_land(self):
        """漏报 0: a pane 'working' carrying a need label AND an active board
        blocked appear side by side in needs_you."""
        fleet_raw = {"agents": [
            {"pane": "w1:p1", "agent": "claude", "status": "working",
             "class": "working", "workspace": "w1", "title": "t",
             "labels": {"need": "等拍板：W3"}}]}
        board_raw = payload([board(blocks=[block(key="3", state="blocked")])],
                            [need(key="3")])
        with tempfile.TemporaryDirectory() as td:
            script_path = Path(td) / "board_fold.py"
            script_path.write_text("# stub\n")

            def run(argv, timeout):
                if argv and argv[0] == "my-rules":
                    return json.dumps(fleet_raw)
                return json.dumps(board_raw)
            ctx = {"board_fold_script": str(script_path), "run": run,
                   "which": lambda n: "/usr/bin/" + n}
            c = self.make({
                "fleet": {"fn": hive.collect_fleet, "ttl": 60, "pool": "fast"},
                "boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: len(d["needs_you"]) == 2)
            sources = {n["source"] for n in d["needs_you"]}
            self.assertEqual(sources, {"fleet", "board"}, "both sides must land")
            by = {n["source"]: n for n in d["needs_you"]}
            self.assertIn("等拍板", by["fleet"]["reason"])
            self.assertEqual(by["board"]["gate"], "merge")
            self.assertTrue(by["board"]["url"].startswith("https://"))

    def test_s11_board_only_bee_is_an_honest_record(self):
        """A Claude subagent with no OS process: source board, recorded state,
        and NO fake live-heartbeat animation."""
        with tempfile.TemporaryDirectory() as td:
            b = board(blocks=[
                block(key="2", state="delivered",
                      worker={"kind": "claude", "model": "Claude · Opus",
                              "name": "bee-7"},
                      deliverable_url="https://example.invalid/pr/9"),
                block(key="4", state="working", worker={"kind": "claude"})])
            ctx = self.ctx(td, payload([b]))
            c = self.make({"boards": self.board_spec()}, ctx)
            d = self.get_until(c, lambda d: len(d["bees"]) == 2)
            by_key = {x["block_key"]: x for x in d["bees"]}
            bee7 = by_key["2"]
            self.assertEqual(bee7["source"], "board")
            self.assertEqual(bee7["kind"], "claude")
            self.assertEqual(bee7["model"], "Claude · Opus")
            self.assertEqual(bee7["status"], "delivered")
            self.assertFalse(bee7["fresh"])
            self.assertFalse(bee7["animated"])
            self.assertTrue(bee7["board_recorded"])
            self.assertEqual(bee7["deliverable_url"], "https://example.invalid/pr/9")
            self.assertEqual(by_key["4"]["status"], "working")
            self.assertNotIn("pane", by_key["4"])

    def test_s12_explicit_key_merges_similarity_does_not(self):
        """误关联 0 + clean merge: explicit two-sided keys merge; identical
        name/model/time without a shared key stays two bees."""
        fleet = fleet_bee(pane="w1:p1", workspace="w1",
                          corr={"pane": "w1:p1", "session": "tok-1"})
        raw = board(blocks=[block(key="6", corr={"session": "tok-1"},
                                  deliverable_url="https://example.invalid/pr/6",
                                  worker={"kind": "claude", "name": "bee-6"})])
        bb = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet), dict(bb)])
        self.assertEqual(len(out), 1, "a shared session key must merge")
        merged = out[0]
        self.assertEqual(set(merged["sources"]), {"fleet", "board"})
        self.assertEqual(merged["board"], "acme/swarm#7")
        self.assertEqual(merged["block_key"], "6")
        self.assertEqual(merged["deliverable_url"], "https://example.invalid/pr/6")
        self.assertTrue(merged["fresh"], "live pane freshness is preserved")
        # pane merge: same workspace, matching generation, fresh record
        fleet2 = fleet_bee(pane="w1:p1", workspace="w1",
                           corr={"pane": "w1:p1", "session": "tok-9",
                                 "generation": 3})
        raw = board(blocks=[block(key="7", corr={"pane": "w1:p1",
                                                "workspace": "w1"},
                                  generation=3)])
        bb2 = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet2), dict(bb2)])
        self.assertEqual(len(out), 1, "pane+workspace+generation+fresh merges")
        # similarity only: same name/model/observed_at, no shared key -> two bees
        fleet3 = fleet_bee(name="bee-6", corr={"pane": "w1:p1",
                                             "session": "tok-other"})
        lookalike = dict(bb, id="board-acme/swarm#7#6-copy", name="bee-6",
                         corr={"pane": "wX:pX"})
        out = hive.merge_bees([dict(fleet3), lookalike])
        self.assertEqual(len(out), 2,
                         "name/model/time similarity without a key must not merge")
        # board bee into a session bee on a shared session token
        sess = {"id": "session-tok-2", "source": "session", "status": "working",
                "corr": {"token": "tok-2"}, "observed_at": NOW}
        raw = board(blocks=[block(key="8", corr={"session": "tok-2"})])
        bb3 = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(sess), bb3])
        self.assertEqual(len(out), 1)
        self.assertEqual(set(out[0]["sources"]), {"session", "board"})

    def test_s13_one_target_one_bee_and_claim_wins(self):
        """误关联 0 + 1:1 merge: the exact claim_token pass runs first, a
        session match carrying a DIFFERENT claim is vetoed, and one target
        never absorbs a second board bee — the other block stays its own bee."""
        fleet = fleet_bee(pane="w1:p1", workspace="w1",
                          corr={"session": "S", "claim_token": "B"})
        raw = board(blocks=[
            block(key="1", state="delivered",
                  corr={"session": "S", "claim_token": "A"},
                  deliverable_url="https://example.invalid/pr/1"),
            block(key="2", state="working",
                  corr={"session": "S", "claim_token": "B"},
                  deliverable_url="https://example.invalid/pr/2")])
        bb1, bb2 = hive.board_bees(raw, NOW)
        out = hive.merge_bees([dict(fleet), bb1, bb2])
        self.assertEqual(len(out), 2, "block 1 must stay its own board bee")
        merged = next(b for b in out if b["source"] == "fleet")
        self.assertEqual(set(merged["sources"]), {"fleet", "board"})
        self.assertEqual(merged["block_key"], "2",
                         "the exact claim_token match wins, not the first block")
        self.assertEqual(merged["deliverable_url"],
                         "https://example.invalid/pr/2")
        lone = next(b for b in out if b["source"] == "board")
        self.assertEqual(lone["block_key"], "1")
        self.assertNotIn("sources", lone)
        # two bare-session blocks on the same session: the first merges, the
        # second stays its own board bee — a target never absorbs two.
        fleet2 = fleet_bee(pane="w1:p2", workspace="w1", corr={"session": "S2"})
        raw = board(blocks=[
            block(key="4", state="working", corr={"session": "S2"}),
            block(key="5", state="delivered", corr={"session": "S2"},
                  deliverable_url="https://example.invalid/pr/5")])
        bb3, bb4 = hive.board_bees(raw, NOW)
        out = hive.merge_bees([dict(fleet2), bb3, bb4])
        self.assertEqual(len(out), 2, "a target absorbs at most one board bee")
        self.assertEqual(out[0]["block_key"], "4")
        self.assertEqual({b["source"] for b in out}, {"fleet", "board"})
        # same session but conflicting integer generations: no merge.
        fleet3 = fleet_bee(pane="w1:p3", workspace="w1",
                           corr={"session": "S3", "generation": 2})
        raw = board(blocks=[block(key="6", state="working",
                                  corr={"session": "S3"}, generation=1)])
        bb5 = hive.board_bees(raw, NOW)[0]
        out = hive.merge_bees([dict(fleet3), bb5])
        self.assertEqual(len(out), 2, "a generation conflict vetoes session match")


def queen_obj(machine="box", pid=4242, session=None, pane=None, at=None, **kw):
    """A board_fold.py `queen` check-in object: top-level fields plus corr."""
    q = {"role": "coordinator", "agent": "claude", "model": "opus",
         "at": at or NOW, "comment_url": "https://example.invalid/q/1",
         "corr": {}}
    for k, v in (("machine", machine), ("pid", pid),
                 ("session", session), ("pane", pane)):
        if v is not None:
            q[k], q["corr"][k] = v, v
    q.update(kw)
    return q


def proc_entry(pid=4242, kind="claude", started_at=None):
    b = {"id": f"proc-{kind}-{pid}", "name": f"{kind} #{pid}", "kind": kind,
         "pid": pid, "mode": "headless", "status": "working",
         "zone": "working", "fresh": True, "source": "local_proc",
         "observed_at": NOW}
    if started_at is not None:
        b["started_at"] = started_at
    return b


def checkin(seconds_ago=120):
    """(ISO stamp, epoch) of a queen check-in that old."""
    at = (datetime.now().astimezone() - timedelta(seconds=seconds_ago)) \
        .isoformat(timespec="seconds")
    return at, hive.iso_epoch(at)


class QueenCoordinatorTest(BoardCase):
    """The four crowned-queen scenarios of issue #23: one coordinator bee per
    identity, crowned only on a verified live match — never on a reused PID."""

    def raw_queen(self, name="acme/swarm#115", blocks=None, **qkw):
        raw = board(name=name, blocks=blocks or [])
        raw["queen"] = queen_obj(**qkw)
        return raw

    def test_q1_live_proc_match_crowns_one_working_bee(self):
        """Queen check-in + a live local process whose machine, pid AND
        start-time check out: the anonymous `claude #<pid>` is absorbed into
        ONE crowned working coordinator bee — no duplicate card."""
        at, rep = checkin()
        raw = self.raw_queen(at=at)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        proc = proc_entry(started_at=rep - 60)
        out = hive.merge_bees([proc, q], hostname="box")
        self.assertEqual(len(out), 1, "the anonymous proc must be absorbed")
        m = out[0]
        self.assertEqual(m["role"], "coordinator")
        self.assertEqual(m["status"], "working")
        self.assertEqual(m["zone"], "working")
        self.assertTrue(m["animated"])
        self.assertTrue(m["fresh"])
        self.assertEqual(m["name"], "蜂后 · #115")
        self.assertEqual(m["boards"], ["acme/swarm#115"])
        self.assertEqual(m["board_urls"],
                         {"acme/swarm#115": "https://example.invalid/acme/swarm/115"})
        self.assertEqual(set(m["sources"]), {"local_proc", "board"})
        self.assertEqual(m["model"], "opus")
        self.assertEqual(m["comment_url"], "https://example.invalid/q/1")
        self.assertNotIn("claude #4242", json.dumps(out, ensure_ascii=False),
                         "the anonymous card must not survive")

    def test_q1b_full_stack_json_never_leaks_machine_or_started_at(self):
        """Through the real cache: the crowned bee lands once, and the private
        machine hostname, corr and started_at never reach /api/hive JSON."""
        at, rep = checkin()
        raw = self.raw_queen(at=at, machine="qhost42")
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload([raw]), hostname="qhost42")
            c = self.make({
                "boards": self.board_spec(),
                "local": {"fn": lambda ctx: {"status": "ok",
                                             "bees": [proc_entry(started_at=rep - 60)]},
                          "ttl": 60, "pool": "fast"}}, ctx)
            d = self.get_until(c, lambda d: len(d["bees"]) == 1
                               and d["bees"][0].get("role") == "coordinator")
            m = d["bees"][0]
            self.assertEqual((m["status"], m["animated"]), ("working", True))
            self.assertEqual(set(m["sources"]), {"local_proc", "board"})
            blob = json.dumps(d, ensure_ascii=False)
            for leak in ("qhost42", '"machine"', '"started_at"', '"corr"'):
                self.assertNotIn(leak, blob, leak)

    def test_q2_no_live_match_sleeps_honestly(self):
        """Queen check-in but the session is not running here: ONE resting
        coordinator that never pretends to be working."""
        at, rep = checkin()
        raw = self.raw_queen(at=at)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        out = hive.merge_bees([q], hostname="box")
        self.assertEqual(len(out), 1)
        m = out[0]
        self.assertEqual(m["role"], "coordinator")
        self.assertEqual(m["status"], "sleeping")
        self.assertEqual(m["zone"], "resting")
        self.assertFalse(m["animated"])
        self.assertFalse(m["fresh"])
        self.assertIn("未在本机运行", m["note"])
        self.assertNotIn("claude #4242", json.dumps(out, ensure_ascii=False))
        # a foreign machine never matches this host either
        raw2 = self.raw_queen(at=at, machine="other-box")
        q2 = hive.queen_bee(raw2, raw2["queen"], NOW)
        out2 = hive.merge_bees([proc_entry(started_at=rep - 60), q2],
                               hostname="box")
        self.assertEqual(len(out2), 2, "a foreign-machine queen must not merge")

    def test_q3_two_boards_one_queen(self):
        """Boards #115 and #117 reporting the same (machine, pid): ONE crowned
        bee carrying both boards — with a live match crowned, without resting."""
        at, rep = checkin()
        r1 = self.raw_queen("acme/swarm#115", at=at)
        r2 = self.raw_queen("acme/swarm#117", at=at)
        q1 = hive.queen_bee(r1, r1["queen"], NOW)
        q2 = hive.queen_bee(r2, r2["queen"], NOW)
        proc = proc_entry(pid=4242, started_at=rep - 60)
        out = hive.merge_bees([q1, q2, proc], hostname="box")
        self.assertEqual(len(out), 1, "two check-ins, one live queen")
        m = out[0]
        self.assertEqual(m["role"], "coordinator")
        self.assertTrue(m["animated"])
        self.assertEqual(m["name"], "蜂后 · #115 #117")
        self.assertEqual(m["boards"], ["acme/swarm#115", "acme/swarm#117"])
        self.assertEqual(set(m["board_urls"]),
                         {"acme/swarm#115", "acme/swarm#117"})
        self.assertEqual(set(m["sources"]), {"local_proc", "board"})
        # nothing live: the aggregated queen still rests as ONE card
        out2 = hive.merge_bees([dict(q1), dict(q2)], hostname="box")
        self.assertEqual(len(out2), 1)
        self.assertEqual(out2[0]["name"], "蜂后 · #115 #117")
        self.assertEqual(out2[0]["status"], "sleeping")
        self.assertFalse(out2[0]["animated"])
        # different identities stay two separate queens
        raw3 = self.raw_queen("acme/swarm#119", at=at, machine="other", pid=7)
        q3 = hive.queen_bee(raw3, raw3["queen"], NOW)
        out3 = hive.merge_bees([dict(q1), dict(q2), q3], hostname="box")
        self.assertEqual(len(out3), 2)

    def test_q4_reused_pid_never_steals_the_crown(self):
        """A process that started AFTER the check-in is a reused PID: no merge,
        the new process stays its own plain local_proc bee, the old queen rests."""
        at, rep = checkin()
        raw = self.raw_queen(at=at)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        proc = proc_entry(started_at=rep + 60)     # > rep + 5s grace: reused
        out = hive.merge_bees([proc, q], hostname="box")
        self.assertEqual(len(out), 2, "PID reuse must never merge")
        plain = next(b for b in out if b["source"] == "local_proc")
        self.assertEqual(plain["name"], "claude #4242")
        self.assertNotEqual(plain.get("role"), "coordinator")
        self.assertNotIn("board", plain.get("sources") or [])
        rest = next(b for b in out if b.get("role") == "coordinator")
        self.assertEqual(rest["status"], "sleeping")
        self.assertEqual(rest["zone"], "resting")
        self.assertFalse(rest["animated"])
        # unverifiable start time refuses too — never guess
        out2 = hive.merge_bees([proc_entry(), dict(q)], hostname="box")
        self.assertEqual(len(out2), 2)
        # inside the 5 s grace the same process is still provably old enough
        out3 = hive.merge_bees([proc_entry(started_at=rep + 4), dict(q)],
                               hostname="box")
        self.assertEqual(len(out3), 1)
        self.assertEqual(out3[0]["role"], "coordinator")

    def test_queen_pane_and_session_keys_merge(self):
        """Explicit keys first: a pane check-in crowns the live pane; a fresh
        session record merges but keeps honest non-animated wings."""
        at, rep = checkin()
        raw = self.raw_queen(machine=None, pid=None, pane="w1:p1", at=at)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        pane = fleet_bee(pane="w1:p1", corr={"pane": "w1:p1", "session": "tok-q"})
        out = hive.merge_bees([pane, q], hostname="box")
        self.assertEqual(len(out), 1)
        m = out[0]
        self.assertEqual(set(m["sources"]), {"fleet", "board"})
        self.assertEqual(m["role"], "coordinator")
        self.assertTrue(m["animated"])
        raw2 = self.raw_queen(machine=None, pid=None, session="tok-s", at=at)
        q2 = hive.queen_bee(raw2, raw2["queen"], NOW)
        sess = {"id": "session-tok-s", "source": "session", "status": "working",
                "zone": "working", "fresh": True,
                "corr": {"token": "tok-s"}, "observed_at": NOW}
        out2 = hive.merge_bees([sess, q2], hostname="box")
        self.assertEqual(len(out2), 1)
        m2 = out2[0]
        self.assertEqual(set(m2["sources"]), {"session", "board"})
        self.assertEqual(m2["status"], "working")
        self.assertFalse(m2["animated"], "a record never flutters")
        # a session record older than the merge window is no live match
        stale = dict(sess, observed_at=OLD)
        out3 = hive.merge_bees([stale, dict(q2)], hostname="box")
        self.assertEqual(len(out3), 2, "a stale record is not a live match")

    def test_foreign_machine_queen_never_claims_local(self):
        """A check-in naming another machine must crown nothing local: the
        machine guard fires before any session/pane/pid key match, so a queen
        on otherbox can never steal thisbox's pane, session or process."""
        at, rep = checkin()
        pane = fleet_bee(pane="w1:p1", corr={"pane": "w1:p1", "session": "tok-f"})
        sess = {"id": "session-tok-q", "source": "session", "status": "working",
                "zone": "working", "fresh": True,
                "corr": {"token": "tok-q"}, "observed_at": NOW}
        proc = proc_entry(pid=99, started_at=rep - 60)
        raw = self.raw_queen(machine="otherbox", pid=99, pane="w1:p1",
                             session="tok-q", at=at)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        out = hive.merge_bees([pane, sess, proc, q], hostname="thisbox")
        self.assertEqual(len(out), 4, "a foreign queen must not absorb anything")
        by_src = {b["source"]: b for b in out}
        for src in ("fleet", "session", "local_proc"):
            self.assertNotEqual(by_src[src].get("role"), "coordinator", src)
            self.assertNotIn("board", by_src[src].get("sources") or [], src)
        queen = next(b for b in out if b.get("role") == "coordinator")
        self.assertEqual(queen["status"], "sleeping")
        self.assertEqual(queen["zone"], "resting")

    def test_queen_pane_key_needs_a_fresh_matching_check_in(self):
        """A bare pane id is recycled like a pid: the check-in's own
        reported_at must be inside the merge window and a reported workspace
        must not contradict the live pane's."""
        pane = fleet_bee(pane="w1:p1", workspace="w1", corr={"pane": "w1:p1"})
        raw = self.raw_queen(machine=None, pid=None, pane="w1:p1", at=OLD)
        q = hive.queen_bee(raw, raw["queen"], NOW)
        out = hive.merge_bees([dict(pane), q], hostname="box")
        self.assertEqual(len(out), 2, "a stale check-in's pane id must not merge")
        queen = next(b for b in out if b.get("role") == "coordinator")
        self.assertEqual(queen["status"], "sleeping")
        self.assertFalse(queen["animated"])
        at, _ = checkin()
        raw2 = self.raw_queen(machine=None, pid=None, pane="w1:p1",
                              workspace="w-old", at=at)
        q2 = hive.queen_bee(raw2, raw2["queen"], NOW)
        out2 = hive.merge_bees([dict(pane), q2], hostname="box")
        self.assertEqual(len(out2), 2, "a workspace mismatch must not merge")
        raw3 = self.raw_queen(machine=None, pid=None, pane="w1:p1",
                              workspace="w1", at=at)
        q3 = hive.queen_bee(raw3, raw3["queen"], NOW)
        out3 = hive.merge_bees([dict(pane), q3], hostname="box")
        self.assertEqual(len(out3), 1, "same workspace + fresh still merges")
        self.assertEqual(out3[0]["role"], "coordinator")

    def test_queens_on_different_machines_stay_separate(self):
        """Pane ids are machine-local: otherbox's w1:p1 and thirdbox's w1:p1
        are two different coordinators, never one aggregated queen."""
        at, _ = checkin()
        r1 = self.raw_queen("acme/swarm#115", machine="otherbox", pid=99,
                            pane="w1:p1", at=at)
        r2 = self.raw_queen("acme/swarm#117", machine="thirdbox", pid=99,
                            pane="w1:p1", at=at)
        q1 = hive.queen_bee(r1, r1["queen"], NOW)
        q2 = hive.queen_bee(r2, r2["queen"], NOW)
        out = hive.merge_bees([q1, q2], hostname="thisbox")
        self.assertEqual(len(out), 2, "a pane match across machines must not merge")
        self.assertEqual({q["boards"][0] for q in out},
                         {"acme/swarm#115", "acme/swarm#117"})
        # the same machine in a different case still aggregates on (machine, pid)
        r3 = self.raw_queen("acme/swarm#119", machine="OTHERBOX", pid=99, at=at)
        q3 = hive.queen_bee(r3, r3["queen"], NOW)
        out2 = hive.merge_bees([dict(q1), q3], hostname="thisbox")
        self.assertEqual(len(out2), 1, "machine names compare case-insensitively")
        self.assertEqual(out2[0]["boards"],
                         ["acme/swarm#115", "acme/swarm#119"])
        # but a pane match against a check-in naming no machine stays separate
        r4 = self.raw_queen("acme/swarm#121", machine=None, pid=None,
                            pane="w1:p1", at=at)
        q4 = hive.queen_bee(r4, r4["queen"], NOW)
        out3 = hive.merge_bees([dict(q1), q4], hostname="thisbox")
        self.assertEqual(len(out3), 2,
                         "one-sided machine + bare pane must not merge")

    def test_queen_never_overwrites_a_worker_claimed_pane(self):
        """A fleet pane already merged with a worker board block is spoken
        for: a queen check-in matching its pane stays a resting bee instead of
        crowning the worker's pane."""
        at, _ = checkin()
        pane = fleet_bee(pane="w1:p1", workspace="w1",
                         corr={"pane": "w1:p1", "session": "tok-w"})
        raw = board(blocks=[block(key="6", state="working",
                                  corr={"session": "tok-w"},
                                  worker={"kind": "claude", "name": "bee-6"})])
        wb = hive.board_bees(raw, NOW)[0]
        qraw = self.raw_queen(machine=None, pid=None, pane="w1:p1", at=at)
        q = hive.queen_bee(qraw, qraw["queen"], NOW)
        out = hive.merge_bees([pane, wb, q], hostname="box")
        self.assertEqual(len(out), 2, "a worker-claimed pane must not be crowned")
        merged = next(b for b in out if b["source"] == "fleet")
        self.assertEqual(merged["block_key"], "6")
        self.assertEqual(merged["role"], "worker")
        queen = next(b for b in out if b.get("role") == "coordinator")
        self.assertEqual(queen["status"], "sleeping")
        self.assertFalse(queen["animated"])

    def test_queen_check_in_needs_identity(self):
        """queen entries without a usable identity produce no bee."""
        raw = board(blocks=[])
        for bad in (None, "str", {}, {"role": "worker", "machine": "box", "pid": 1},
                    {"machine": "box"}, {"pid": 1}, {"machine": "box", "pid": 0}):
            raw["queen"] = bad
            self.assertIsNone(hive.queen_bee(raw, bad, NOW), bad)

    def test_collect_boards_emits_the_coordinator_bee(self):
        """The fold's queen object rides out of collect_boards as a recorded
        coordinator bee; boards with status != ok contribute nothing."""
        at, rep = checkin()
        dead = self.raw_queen("acme/swarm#9", at=at)
        dead["status"] = "error"
        live = self.raw_queen("acme/swarm#115", at=at)
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, payload([dead, live], status="partial"))
            v = hive.collect_boards(ctx)
        queens = [b for b in v["bees"] if b.get("role") == "coordinator"]
        self.assertEqual(len(queens), 1, "an unreachable board's queen is inert")
        qb = queens[0]
        self.assertEqual(qb["source"], "board")
        self.assertEqual(qb["boards"], ["acme/swarm#115"])
        self.assertEqual(qb["corr"]["machine"], "box")
        self.assertEqual(qb["corr"]["pid"], 4242)
        self.assertEqual(qb["queen_reported_at"], at)


class LatencyAndGuardTest(BoardCase):
    """25 s board TTL visibility bound + demo-mode privacy guard."""

    def test_board_source_is_25s_slow_lane(self):
        c = hive.live_cache()
        self.addCleanup(c.close)
        self.assertEqual(c.sources["boards"].ttl, 25.0)
        self.assertEqual(c.sources["boards"].pool, "slow")
        self.assertIs(c.sources["boards"].fn, hive.collect_boards)

    def test_change_visible_within_one_ttl_plus_fetch(self):
        """With a shortened TTL the board change lands within 1 TTL + fetch —
        far under the 40 s contract (upstream ≤5 s + TTL 25 s)."""
        box = {"state": "ready"}
        with tempfile.TemporaryDirectory() as td:
            ctx = self.ctx(td, lambda: payload(
                [board(blocks=[block(key="2", state=box["state"])])]))
            c = self.make({"boards": self.board_spec(ttl=0.2)}, ctx)
            d0 = self.get_until(c, lambda d: d["sources"]["boards"]["status"] == "ok")
            self.assertEqual(d0["bees"], [])          # ready emits no active bee
            box["state"] = "blocked"
            t0 = time.monotonic()
            time.sleep(0.3)                            # let the TTL expire
            d = self.get_until(
                c, lambda d: any(b.get("board_state") == "blocked"
                                 for b in d["bees"]))
            self.assertLess(time.monotonic() - t0, 10.0,
                            "board change must be visible far below 40 s")
            self.assertEqual(d["boards"][0]["blocks"][0]["state"], "blocked")

    def test_demo_never_runs_board_fold_or_leaks_urls(self):
        """--demo: board_fold.py is never invoked and no real board URL can
        appear — every link is example.invalid."""
        with patch.object(hive, "default_run",
                          side_effect=AssertionError("demo ran a subprocess")):
            c = hive.live_cache(demo=True)
            self.addCleanup(c.close)
            d = c.get()
            for _ in range(60):
                if d["boards"]:
                    break
                time.sleep(0.05)
                d = c.get()
        self.assertIs(c.sources["boards"].fn, hive._demo_boards)
        self.assertEqual(d["mode"], "demo")
        self.assertTrue(d["coverage"]["boards"]["connected"])
        blob = json.dumps(d, ensure_ascii=False)
        self.assertNotIn("github.com", blob)
        urls = [d["boards"][0]["url"]] + [n["url"] for n in d["needs_you"]
                                        if n.get("url")]
        self.assertTrue(urls)
        for u in urls:
            self.assertTrue(u.startswith("https://example.invalid"), u)
        self.assertEqual(d["boards"][0]["board"], "demo/example#1")

    def test_http_url_only_passes_clickable_links(self):
        self.assertEqual(hive.http_url("https://example.invalid/x"),
                         "https://example.invalid/x")
        for bad in ("javascript:alert(1)", "data:text/html,x", "file:///etc",
                    "ftp://x", " ", "", None, 42):
            self.assertIsNone(hive.http_url(bad), bad)


if __name__ == "__main__":
    unittest.main()
