"""swarm status.py --json -> `tasks` source -> /api/hive cards. Fake scripts only."""
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

import hive
import wizard
from test_hive import until


def job(i, role, state, model="m1", **kw):
    return {"id": i, "role": role, "state": state, "model": model, "client": "codex",
            "repo": "r", "sha": "abc", **kw}


class SwarmStatusTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        steps = self.dir / "steps.toml"
        steps.write_text('steps = [{id = "x", group = "g", title = "t", check = "true", manual = "echo hi"}]\n')
        self.srv = wizard.serve(steps, port=0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close()))

    def script(self, body):
        p = self.dir / "status.py"
        p.write_text(body)
        return p

    def serve_json(self, payload):
        return self.script(f"import json\nprint(json.dumps({payload!r}))\n")

    def hive_of(self, script):
        ctx = {"status_script": script, "run": hive.default_run}
        c = hive.HiveCache({"tasks": {"fn": hive.collect_tasks, "ttl": 60, "pool": "fast"}}, ctx=ctx)
        self.addCleanup(c.close)
        self.srv.hive = c
        req = urllib.request.Request(f"http://127.0.0.1:{self.srv.server_address[1]}/api/hive",
                                     headers={"X-Wizard-Token": self.srv.token})

        def fetch():
            with urllib.request.urlopen(req) as r:
                assert r.status == 200
                return json.loads(r.read())
        fetch()
        until(lambda: fetch()["task_status"]["status"] != "collecting")
        return fetch()

    def test_states_mapped_from_backend(self):
        jobs = [job("t1", "queen", "running"), job("t2", "worker", "stalled", idle_seconds=900),
                job("t3", "guard", "ok", exit=0), job("t4", "scout", "failed", exit=2)]
        d = self.hive_of(self.serve_json({"version": 1, "jobs": jobs}))
        by = {b["id"]: b for b in d["bees"]}
        self.assertEqual(d["task_status"]["count"], 4)
        self.assertEqual((by["t1"]["status"], by["t1"]["zone"], by["t1"]["role_label"]),
                         ("running", "working", "蜂后"))
        self.assertEqual((by["t2"]["status"], by["t2"]["zone"]), ("stalled", "attention"))
        self.assertEqual((by["t3"]["status"], by["t3"]["role_label"]), ("进程正常退出", "守卫蜂"))
        self.assertEqual((by["t4"]["status"], by["t4"]["zone"]), ("failed", "attention"))
        self.assertEqual(by["t2"]["model"], "m1")

    def test_same_role_two_models_stay_two_cards(self):
        jobs = [job("a1", "worker", "ok", "swe-2-max"), job("a2", "worker", "running", "swe-2-high")]
        d = self.hive_of(self.serve_json({"version": 1, "jobs": jobs}))
        cards = {b["id"]: b["model"] for b in d["bees"]}
        self.assertEqual(cards, {"a1": "swe-2-max", "a2": "swe-2-high"})

    def test_empty(self):
        d = self.hive_of(self.serve_json({"version": 1, "jobs": []}))
        self.assertEqual(d["task_status"], {"status": "ok", "count": 0, "note": "暂无任务"})
        self.assertEqual(d["bees"], [])

    def test_failures(self):
        cases = {"exit": self.script("import sys\nsys.exit(3)\n"),
                 "garbage": self.script("print('{nope')\n"),
                 "version": self.serve_json({"version": 2, "jobs": []}),
                 "missing": self.dir / "nope.py"}
        for name, sc in cases.items():
            with self.subTest(name):
                d = self.hive_of(sc)
                self.assertEqual(d["task_status"]["status"], "error")
                self.assertEqual(d["task_status"]["note"], "状态暂不可用")
                self.assertEqual(d["task_status"]["count"], 0)

    def test_find_status_script_env_wins_even_if_missing(self):
        p = hive.find_status_script({"MUSEHIVE_STATUS_SCRIPT": "/nonexistent/status.py"})
        self.assertEqual(str(p), "/nonexistent/status.py")

    def test_unconfigured(self):
        self.assertEqual(hive.collect_tasks({})["status"], "unconfigured")


if __name__ == "__main__":
    unittest.main()
