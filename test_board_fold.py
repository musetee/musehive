import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import board_fold


class BoardIssueStateTest(unittest.TestCase):
    def test_closed_issue_contributes_no_board_or_needs(self):
        board = "acme/swarm#1"
        with tempfile.TemporaryDirectory() as td:
            fixture = Path(td) / "boards.json"
            fixture.write_text(json.dumps([{
                "board": board, "state": "cLoSeD",
                "body": '```handoff-event\n{"type":"blocked","request_id":"p1","generation":0}\n```',
            }]))
            with patch.object(board_fold, "board_list", return_value=([board], [])):
                result = board_fold.collect(fixture)
        self.assertTrue(result["configured"])
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["boards"], [])
        self.assertEqual(result["needs_you"], [])

    def test_open_and_legacy_fixtures_fold_identically(self):
        board = "acme/swarm#1"
        issue = {"board": board, "body": '```handoff-event\n'
                 '{"type":"blocked","request_id":"p1","generation":0}\n```'}
        with tempfile.TemporaryDirectory() as td, patch.object(
                board_fold, "board_list", return_value=([board], [])), patch.object(
                board_fold, "now_iso", return_value="t"):
            fixture = Path(td) / "boards.json"
            fixture.write_text(json.dumps([issue]))
            legacy = board_fold.collect(fixture)
            fixture.write_text(json.dumps([dict(issue, state="OPEN")]))
            self.assertEqual(board_fold.collect(fixture), legacy)
        self.assertEqual(legacy["boards"][0]["summary"]["blocked"], 1)
        self.assertEqual([n["board"] for n in legacy["needs_you"]], [board])

    def test_live_read_requests_and_preserves_state(self):
        with patch.object(board_fold.subprocess, "Popen") as popen:
            popen.return_value.communicate.return_value = (b'{"state":"CLOSED"}', b'')
            popen.return_value.returncode = 0
            issue, error = board_fold.fetch_gh("acme/swarm#1", 1)
        self.assertEqual(popen.call_args.args[0][-2:], ["--json", "title,url,body,comments,state"])
        self.assertEqual(error, "")
        self.assertEqual(issue["state"], "CLOSED")
        self.assertEqual(board_fold.normalize_issue({})["state"], "OPEN")
