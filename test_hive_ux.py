import json
import tempfile
import unittest
from pathlib import Path

import hive

OBS = "2026-11-30T22:00:00+01:00"


def proc(pid, name="agy"):
    return hive.proc_bee(pid, [name], OBS)


def task(pid, state="running"):
    return hive.task_bee({"id": f"t{pid}", "role": "worker", "state": state, "pid": pid,
                          "started": OBS})


class HiveUxTest(unittest.TestCase):
    def test_agy_recognised(self):
        self.assertEqual(proc(5)["mode"], "interactive")
        for flag in ("--print", "-p"):
            b = hive.proc_bee(6, ["agy", flag, "hi"], OBS)
            self.assertEqual((b["kind"], b["mode"]), ("agy", "headless"))

    def _proc_dir(self, pid, start):
        d = Path(tempfile.mkdtemp())
        (d / str(pid)).mkdir()
        tail = " ".join(["S"] + ["0"] * 18 + [str(start)])
        (d / str(pid) / "stat").write_text(f"{pid} (a) b) {tail} 0\n")
        return d

    def test_queen_crowned_and_pid_reuse_refused(self):
        d = self._proc_dir(42, 777)
        claim = {"pid": 42, "pid_starttime": 777, "model": "M", "name": None,
                 "reported_at": OBS}
        out = hive.apply_queen_claim([proc(42), proc(43)], claim, d)
        self.assertEqual((out[0]["role"], out[0]["model"], out[0]["role_label"]),
                         ("coordinator", "M", "蜂后"))
        self.assertEqual(out[0]["name"], "蜂后 · 在岗")
        self.assertNotIn("role", out[1])
        bad = dict(claim, pid_starttime=1)
        self.assertNotIn("role", hive.apply_queen_claim([proc(42)], bad, d)[0])
        self.assertEqual(hive.apply_queen_claim([proc(42)], dict(claim, pid_starttime=None), d)[0]["role"],
                         "coordinator")

    def test_read_queen_claim(self):
        f = Path(tempfile.mkdtemp()) / "q.json"
        self.assertIsNone(hive.read_queen_claim({"queen_file": f}))
        f.write_text("{bad")
        self.assertIsNone(hive.read_queen_claim({"queen_file": f}))
        f.write_text(json.dumps({"pid": 3}))
        self.assertEqual(hive.read_queen_claim({"queen_file": f})["pid"], 3)
        ctx = hive.default_ctx(env={"MUSEHIVE_QUEEN_FILE": "/x/q.json"})
        self.assertEqual(ctx["queen_file"], Path("/x/q.json"))

    def test_dedup_active_task_only(self):
        out = hive.merge_bees([proc(10), proc(11), task(10)], hostname="box")
        self.assertEqual(sorted(b["id"] for b in out), ["proc-agy-11", "t10"])
        out = hive.merge_bees([proc(10), task(10, "ok")], hostname="box")
        self.assertEqual(len(out), 2)

    def test_stopped_maps_to_resting(self):
        b = task(1, "stopped")
        self.assertEqual((b["zone"], b["status"]), ("resting", "已手动停止"))


if __name__ == "__main__":
    unittest.main()
