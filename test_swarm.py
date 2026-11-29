"""Read-only roster contract; all session files stay inside temporary directories."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import swarm


class SnapshotTest(unittest.TestCase):
    def test_session_record_is_allowlisted_and_not_a_heartbeat(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "session.json"
            raw = json.dumps({"token": "example-session", "kind": "claude", "status": "launched",
                              "prompt": "PRIVATE", "argv": ["secret"], "cwd": "/private"})
            path.write_text(raw)
            before = path.stat().st_mtime_ns
            data = swarm.snapshot(folder)
            row = data["members"][0]
            self.assertEqual(row["status"], "launched")  # never invented 'working'
            self.assertEqual(row["model"], "Model not reported")
            self.assertNotIn("PRIVATE", json.dumps(data))
            self.assertEqual(set(row), {"name", "role", "model", "kind", "status", "updated_at"})
            self.assertEqual(path.read_text(), raw)
            self.assertEqual(path.stat().st_mtime_ns, before)
            self.assertEqual([p.name for p in Path(folder).iterdir()], ["session.json"])

    def test_exported_session_live_status_wins(self):
        row = swarm.member({"token": "example-session", "status": "launched", "live": {"status": "lost"}})
        self.assertEqual(row["status"], "lost")
        for status in (None, "unrecognized", [], {}):
            self.assertEqual(swarm.member({"name": "bee", "status": status})["status"], "unknown")

    def test_partial_live_object_keeps_recorded_status(self):
        for status in ("working", "waiting", "sleeping", "launched"):
            row = swarm.member({"name": "bee", "status": status, "live": {"reason": "no probe"}})
            self.assertEqual(row["status"], status)
        for live_status in ("unknown", None):
            row = swarm.member({"name": "bee", "status": "launched", "live": {"status": live_status}})
            self.assertEqual(row["status"], "unknown")

    def test_structured_roster_and_demo(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            path.write_text(json.dumps([{"name": "coordinator", "role": "coordinator",
                                        "status": "working", "model": "Reported model"},
                                       {"name": "scout", "status": "sleeping"}]))
            rows = swarm.snapshot(path)["members"]
            self.assertEqual([r["status"] for r in rows], ["working", "sleeping"])
            self.assertEqual(rows[0]["role"], "coordinator")
        demo = swarm.snapshot(demo=True)
        self.assertEqual(demo["mode"], "demo")
        self.assertEqual(len(demo["members"]), 7)
        self.assertEqual(sum(r["status"] == "waiting" for r in demo["members"]), 2)

    def test_missing_default_source_is_empty_without_creating_it(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"XDG_STATE_HOME": folder}):
            self.assertEqual(swarm.snapshot()["mode"], "empty")
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_unreadable_directory_is_an_error_not_an_empty_swarm(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sessions"
            path.mkdir()
            path.chmod(0)
            try:
                self.assertEqual(swarm.snapshot(path)["mode"], "error")
            finally:
                path.chmod(0o700)

    def test_inaccessible_default_parent_returns_a_clean_error(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict("os.environ", {"XDG_STATE_HOME": folder}):
            path = Path(folder) / "my-rules"
            path.mkdir()
            path.chmod(0)
            try:
                self.assertEqual(swarm.snapshot()["mode"], "error")
            finally:
                path.chmod(0o700)

    def test_bad_explicit_source_is_never_replaced_with_demo(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "roster.json"
            for raw in ("not json", '"secret"', '{"prompt":"private"}', '[{},1]',
                        "[" + ",".join('{"name":"bee"}' for _ in range(201)) + "]",
                        " " * 1_048_577):
                path.write_text(raw)
                data = swarm.snapshot(path)
                self.assertEqual(data["mode"], "error")
                self.assertEqual(data["members"], [])
                self.assertNotIn(folder, json.dumps(data))
            self.assertEqual(swarm.snapshot(Path(folder) / "missing")["mode"], "error")
