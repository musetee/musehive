"""Built-in quota / board_fold collectors: discovery, overrides, direct quota call. Offline."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

import hive

ROOT = Path(hive.__file__).resolve().parent
PANEL = {"hive": 1, "panel": "swarm-quota", "status": "ok", "observed_at": "t",
         "sections": [{"heading": "claude", "columns": [],
                       "rows": [["Session 5h", "80%", "r", "o"]]}]}


class BuiltinCollectors(unittest.TestCase):
    def test_builtin_discovery(self):
        self.assertEqual(hive.find_board_fold_script({}, None), ROOT / "scripts/board_fold.py")
        self.assertEqual(hive.find_quota_script({}), ROOT / "scripts/quota.py")

    def test_env_overrides_win(self):
        with tempfile.TemporaryDirectory() as d:
            bf, q = Path(d) / "bf.py", Path(d) / "q.py"
            bf.write_text("")
            q.write_text("")
            self.assertEqual(hive.find_board_fold_script(
                {"MUSEHIVE_BOARD_FOLD_SCRIPT": str(bf)}, None), bf)
            self.assertEqual(hive.find_quota_script({"MUSEHIVE_QUOTA_SCRIPT": str(q)}), q)

    def test_collect_quota_direct(self):
        calls = []

        def run(cmd, timeout=None):
            calls.append(cmd)
            return json.dumps(PANEL)
        out = hive.collect_quota({"quota_script": "/x/quota.py", "hive_script": None, "run": run})
        self.assertEqual(calls[0], [sys.executable, "/x/quota.py", "--hive-json"])
        self.assertEqual(out["status"], "ok")
        w = out["vendors"][0]["windows"][0]
        self.assertEqual((out["vendors"][0]["vendor"], w["name"], w["pct"]), ("claude", "Session 5h", 80.0))
        self.assertEqual(out["vendors"][0]["status"], "ok")

    def test_quota_explicitly_disabled(self):
        with self.assertRaises(hive.Unavailable):
            hive.collect_quota({"quota_script": "", "hive_script": None})

    def test_board_fold_explicit_disable_no_fallthrough(self):
        self.assertIsNone(hive.board_fold_script({"board_fold_script": ""}))
        self.assertEqual(hive.board_fold_script({}), ROOT / "scripts/board_fold.py")


if __name__ == "__main__":
    unittest.main()
