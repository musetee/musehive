"""Boss action queue: body rules, command line and the hive seam. Fully offline —
`gh` is always a recording fake, and no test reads the real config file."""
from datetime import date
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

import hive
from scripts import boss_todo as bt
import test_hive

REPO = Path(__file__).resolve().parent
SCRIPT = REPO / "scripts" / "boss_todo.py"
SPEC = "acme/queue#1"
ISSUE_URL = "https://example.invalid/acme/queue/issues/1"
TODAY = date(2026, 3, 20)
NO_CONFIG = {"MUSEHIVE_TODO_CONFIG": "/nonexistent/boss-todo-config"}
VIEW = ["issue", "view", "1", "--repo", "acme/queue", "--json", "body,url,state,title"]
HEAD_03 = "## ✅ 已完成归档 (2026-03)\n<!-- boss-todo-archive:2026-03 -->\n\n"


def setUpModule():
    """Writes take a lock file: keep it out of the real state directory."""
    td = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(td.cleanup)
    NO_CONFIG["MUSEHIVE_TODO_LOCK"] = str(Path(td.name) / "boss_todo.lock")


def body_of(*lines):
    return "\n".join(lines) + "\n"


class FakeGh:
    """Stands in for `gh`: records every call, serves one issue and its comments."""

    def __init__(self, body="", state="OPEN", pages=None, fail=None):
        self.issue = {"body": body, "url": ISSUE_URL, "state": state, "title": "queue"}
        self.pages = pages if pages is not None else [[]]
        self.fail = fail
        self.calls = []

    def __call__(self, argv, stdin=None):
        self.calls.append((list(argv), stdin))
        if self.fail and argv[:len(self.fail)] == self.fail:
            raise bt.TodoError("gh exit 1: boom")
        if argv[:2] == ["issue", "view"]:
            return json.dumps(self.issue)
        if argv[0] == "api" and "PATCH" not in argv:
            return "".join(json.dumps(p) for p in self.pages)
        return ""

    def named(self, *prefix):
        return [c for c in self.calls if c[0][:len(prefix)] == list(prefix)]

    @property
    def writes(self):
        return [c for c in self.calls if c[0] != VIEW]


def cli(argv, gh, env=None, today=TODAY):
    out, err = io.StringIO(), io.StringIO()
    code = bt.main(argv, run=gh, env=NO_CONFIG if env is None else env,
                   today=today, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


class ParseTest(unittest.TestCase):
    def test_full_and_minimal_lines(self):
        p = bt.parse_body(body_of(
            "- [ ] [pr-38] [2026-03-19] (~15m) 审 PR — [打开](https://example.invalid/pr/38)",
            "- [ ] [bare] [2026-03-18] 只有标题"))
        full, bare = p.items
        self.assertEqual(full, bt.Item("pr-38", date(2026, 3, 19), "审 PR", 15,
                                       "https://example.invalid/pr/38", False))
        self.assertEqual(bare, bt.Item("bare", date(2026, 3, 18), "只有标题"))
        self.assertEqual(bt.render_item(full), "- [ ] [pr-38] [2026-03-19] (~15m) 审 PR"
                         " — [打开](https://example.invalid/pr/38)")

    def test_ticked_lines_in_both_sections_and_crlf(self):
        p = bt.parse_body(
            "- [x] [a] [2026-03-19] 小写\r\n- [X] [b] [2026-03-19] 大写\r\n\r\n"
            "<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>\r\n\r\n"
            "- [x] [c] [2026-01-01] 冰层里打勾\r\n- [ ] [d] [2026-01-02] 冰层\r\n\r\n"
            "</details>\r\n")
        self.assertEqual([(i.key, i.done) for i in p.items],
                         [("a", True), ("b", True), ("c", True), ("d", False)])
        self.assertEqual((p.header, p.other), ((), ()))

    def test_header_and_unknown_lines_are_kept(self):
        raw = body_of("# 老板待办", "", "勾掉即完成。", "",
                      "- [ ] [a] [2026-03-19] 一件事",
                      "- [ ] 手写的一行", "- [ ] [bad] [2026-13-45] 日期不合法",
                      "<details>", "别人的折叠", "</details>")
        p = bt.parse_body(raw)
        self.assertEqual(p.header, ("# 老板待办", "", "勾掉即完成。"))
        self.assertEqual([i.key for i in p.items], ["a"])
        self.assertEqual(p.other, ("- [ ] 手写的一行", "- [ ] [bad] [2026-13-45] 日期不合法",
                                   "<details>", "别人的折叠", "</details>"))
        out, _ = bt.sweep_and_render(p, TODAY)
        for line in p.header + p.other:
            self.assertIn(line, out.splitlines())

    def test_non_http_link_is_never_a_link(self):
        p = bt.parse_body("- [ ] [a] [2026-03-19] 标题 — [打开](javascript:alert(1))\n")
        self.assertIsNone(p.items[0].url)


class RulesTest(unittest.TestCase):
    def test_rule1_newest_on_top_dated_today(self):
        p = bt.parse_body("- [ ] [old] [2026-03-18] 旧的\n")
        p = bt.upsert_item(p, "new", "新的", TODAY, minutes=5,
                           url="https://example.invalid/x")
        out, archived = bt.sweep_and_render(p, TODAY)
        self.assertEqual(out.splitlines()[0], "- [ ] [new] [2026-03-20] (~5m) 新的"
                         " — [打开](https://example.invalid/x)")
        self.assertEqual(out.splitlines()[1], "- [ ] [old] [2026-03-18] 旧的")
        self.assertEqual(archived, [])

    def test_rule2_ticked_items_leave_the_body(self):
        p = bt.parse_body(body_of(
            "- [x] [a] [2026-03-19] 做完了", "- [ ] [b] [2026-03-19] 没做",
            "<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>", "",
            "- [X] [c] [2026-01-01] 冰层里做完了", "", "</details>"))
        out, archived = bt.sweep_and_render(p, TODAY)
        self.assertEqual([i.key for i in archived], ["a", "c"])
        self.assertEqual(out, "- [ ] [b] [2026-03-19] 没做\n")
        self.assertNotIn("[x]", out.lower())

    def test_rule3_same_key_is_replaced_and_moves_up(self):
        p = bt.parse_body(body_of(
            "- [ ] [top] [2026-03-19] 顶上", "- [ ] [dup] [2026-03-18] 旧标题",
            "<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>", "",
            "- [ ] [frozen] [2026-01-01] 冰层旧标题", "", "</details>"))
        p = bt.upsert_item(p, "dup", "新标题", TODAY)
        p = bt.upsert_item(p, "frozen", "重新激活", TODAY)
        out, _ = bt.sweep_and_render(p, TODAY)
        self.assertEqual(out, body_of("- [ ] [frozen] [2026-03-20] 重新激活",
                                      "- [ ] [dup] [2026-03-20] 新标题",
                                      "- [ ] [top] [2026-03-19] 顶上"))

    def test_rule3_hand_made_duplicates_collapse_to_the_first(self):
        p = bt.parse_body(body_of("- [ ] [k] [2026-03-19] 上面",
                                  "- [ ] [k] [2026-03-18] 下面"))
        self.assertEqual(bt.sweep_and_render(p, TODAY)[0],
                         "- [ ] [k] [2026-03-19] 上面\n")

    def test_rule3_an_older_line_above_never_drops_a_newer_one(self):
        p = bt.parse_body(body_of(
            "- [ ] [k] [2026-03-10] 手工挪到上面的旧行", "- [ ] [other] [2026-03-19] 别的",
            "- [ ] [k] [2026-03-19] 新行", "- [ ] [k] [2026-03-19] 同一天的下一行",
            "- [x] [k] [2026-03-20] 打过勾的不参与比较"))
        active, stale, archived = bt.sweep(p, TODAY)
        self.assertEqual([(i.key, i.title) for i in active],
                         [("other", "别的"), ("k", "新行")])
        self.assertEqual((stale, [i.title for i in archived]),
                         ([], ["打过勾的不参与比较"]))
        frozen = bt.parse_body(body_of("- [ ] [k] [2026-01-01] 很旧",
                                       "- [ ] [k] [2026-03-19] 新的"))
        self.assertEqual(bt.sweep_and_render(frozen, TODAY)[0],
                         "- [ ] [k] [2026-03-19] 新的\n",
                         "the stale twin goes, it is not folded")

    def test_upsert_keeps_a_ticked_twin_for_the_archive(self):
        p = bt.upsert_item(bt.parse_body("- [x] [k] [2026-03-19] 上一轮\n"),
                           "k", "下一轮", TODAY)
        out, archived = bt.sweep_and_render(p, TODAY)
        self.assertEqual(out, "- [ ] [k] [2026-03-20] 下一轮\n")
        self.assertEqual([i.title for i in archived], ["上一轮"])

    def test_rule4_stale_items_fold_into_details(self):
        p = bt.parse_body(body_of("- [ ] [fresh] [2026-03-13] 正好七天",
                                  "- [ ] [stale] [2026-03-12] 八天了"))
        out, _ = bt.sweep_and_render(p, TODAY)
        self.assertEqual(out, body_of(
            "- [ ] [fresh] [2026-03-13] 正好七天", "",
            "<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>", "",
            "- [ ] [stale] [2026-03-12] 八天了", "", "</details>"))
        self.assertEqual(bt.sweep_and_render(bt.parse_body(out), TODAY)[0], out,
                         "a second sweep on the same day changes nothing")
        short, _ = bt.sweep_and_render(p, TODAY, stale_days=3)
        self.assertIn("超过 3 天未动", short)
        self.assertTrue(short.startswith(bt.EMPTY_LINE))

    def test_empty_list_placeholder_and_no_empty_details(self):
        out, _ = bt.sweep_and_render(bt.parse_body(""), TODAY)
        self.assertEqual(out, "_当前暂无待办，全部清空。_\n")
        only_stale, _ = bt.sweep_and_render(
            bt.parse_body("- [ ] [s] [2026-01-01] 很久了\n"), TODAY)
        self.assertTrue(only_stale.startswith("_当前暂无待办，全部清空。_\n\n<details>"))
        p = bt.upsert_item(bt.parse_body(out), "k", "第一件", TODAY)
        filled, _ = bt.sweep_and_render(p, TODAY)
        self.assertEqual(filled, "- [ ] [k] [2026-03-20] 第一件\n")

    def test_user_strings_are_sanitized(self):
        p = bt.upsert_item(bt.parse_body(""), "k", "第一行\n- [x] [z] 注入\x00\x1b尾巴", TODAY)
        item = p.items[0]
        self.assertEqual(item.title, "第一行 - [x] [z] 注入 尾巴")
        out, _ = bt.sweep_and_render(p, TODAY)
        self.assertEqual(len(out.splitlines()), 1)
        for bad in ("javascript:alert(1)", "ftp://example.invalid/x", "example.invalid",
                    "https://example.invalid/a b", "https://example.invalid/a)b",
                    "https://example.invalid/\x00"):
            with self.assertRaises(bt.TodoError, msg=bad):
                bt.upsert_item(bt.parse_body(""), "k", "t", TODAY, url=bad)
        for key, title in (("[]", "t"), ("k", " \n ")):
            with self.assertRaises(bt.TodoError):
                bt.upsert_item(bt.parse_body(""), key, title, TODAY)

    def test_new_key_is_taken_as_typed_or_refused(self):
        for bad in ("", " ", "a b", " k", "k\n", "a\tb", "a\u3000b", "a[b", "a]b", "[]",
                    "a\x00b", "a\x1bb", "-k", "k-", "k" * 41):
            with self.assertRaises(bt.TodoError, msg=repr(bad)):
                bt.upsert_item(bt.parse_body(""), bad, "t", TODAY)
        for good in ("k", "pr-38", "发版.v2_final", "k" * 40):
            item = bt.upsert_item(bt.parse_body(""), good, "t", TODAY).items[0]
            self.assertEqual(item.key, good)
            self.assertEqual(bt.parse_item(bt.render_item(item)).key, good,
                             "an accepted key reads back as written")

    def test_overlong_key_never_replaces_its_truncated_twin(self):
        p = bt.parse_body(f"- [ ] [{'k' * 40}] [2026-03-19] 原来那件\n")
        with self.assertRaises(bt.TodoError):
            bt.upsert_item(p, "k" * 40 + "-other", "另一件", TODAY)

    def test_lines_already_in_the_issue_are_still_read_leniently(self):
        p = bt.parse_body(f"- [ ] [a b] [2026-03-19] 手写\n"
                          f"- [ ] [{'k' * 50}] [2026-03-19] 长\n")
        self.assertEqual([i.key for i in p.items], ["a-b", "k" * 40])

    def test_huge_duration_is_read_as_title_not_as_a_number(self):
        huge = "9" * 5000
        p = bt.parse_body(f"- [ ] [k] [2026-03-19] (~{huge}m) 手滑\n"
                          "- [ ] [ok] [2026-03-19] (~99999m) 五位以内\n")
        typo, ok = p.items
        self.assertEqual((typo.key, typo.minutes, ok.minutes), ("k", None, 99999))
        self.assertTrue(typo.title.startswith("(~999"))
        self.assertLessEqual(len(typo.title), bt.MAX_TITLE)

    def test_archive_comment_body(self):
        done = [bt.Item("a", date(2026, 3, 1), "做完了", url="https://example.invalid/a"),
                bt.Item("b", date(2026, 3, 2), "也做完了")]
        first = bt.archive_body("", done[:1], TODAY)
        self.assertEqual(first, HEAD_03 + "- ✅ 2026-03-20 [a] [2026-03-01] 做完了"
                         " — [打开](https://example.invalid/a)\n")
        both = bt.archive_body(first, done + done, TODAY)
        self.assertEqual(both, HEAD_03 + "- ✅ 2026-03-20 [b] [2026-03-02] 也做完了\n"
                         "- ✅ 2026-03-20 [a] [2026-03-01] 做完了"
                         " — [打开](https://example.invalid/a)\n")
        self.assertEqual(bt.archive_body(both, done, TODAY), both)

    def test_archive_retry_on_a_later_day_does_not_repeat_the_line(self):
        done = [bt.Item("a", date(2026, 3, 1), "做完了", url="https://example.invalid/a")]
        first = bt.archive_body("", done, TODAY)
        again = bt.archive_body(first, done, date(2026, 3, 21))
        self.assertEqual(again, first)
        self.assertEqual(bt.archive_body(first, [bt.Item("a", date(2026, 3, 1), "做完了")],
                                         date(2026, 3, 21)), first,
                         "the link is not part of what makes a line the same")
        for other in (bt.Item("a", date(2026, 3, 2), "做完了"),
                      bt.Item("a", date(2026, 3, 1), "又做了一轮"),
                      bt.Item("b", date(2026, 3, 1), "做完了")):
            more = bt.archive_body(first, [other], date(2026, 3, 21))
            self.assertEqual(len(more.splitlines()), 5, other)
            self.assertTrue(more.splitlines()[3].startswith("- ✅ 2026-03-21 "), other)

    def test_archive_keeps_every_line_somebody_else_wrote(self):
        existing = (HEAD_03 + "老板备注：三月的都核对过了  \n\n"
                    "- ✅ 2026-03-02 [a] [2026-03-01] 早先\n"
                    "  这一条后来返工过\n\n"
                    "> 引用一段\n- 手写的一条\n")
        out = bt.archive_body(existing, [bt.Item("b", date(2026, 3, 19), "新做完")], TODAY)
        self.assertEqual(out, HEAD_03 + "- ✅ 2026-03-20 [b] [2026-03-19] 新做完\n\n"
                         + existing[len(HEAD_03):])
        self.assertEqual(bt.archive_body(out, [], TODAY), out)


class ConfigTest(unittest.TestCase):
    def test_flag_then_env_then_file(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "todo"
            cfg.write_text("\n# 注释\n  file/repo#3  \nother/repo#4\n", encoding="utf-8")
            env = {"MUSEHIVE_TODO_CONFIG": str(cfg), "MUSEHIVE_TODO_ISSUE": "env/repo#2"}
            self.assertEqual(bt.resolve_spec("flag/repo#1", env), "flag/repo#1")
            self.assertEqual(bt.resolve_spec(None, env), "env/repo#2")
            self.assertEqual(bt.resolve_spec(None, {"MUSEHIVE_TODO_CONFIG": str(cfg)}),
                             "file/repo#3")
            self.assertIsNone(bt.resolve_spec("not a spec", env),
                              "a malformed flag does not fall through")
            cfg.write_text("# only a comment\n", encoding="utf-8")
            self.assertIsNone(bt.resolve_spec(None, {"MUSEHIVE_TODO_CONFIG": str(cfg)}))
        self.assertIsNone(bt.resolve_spec(None, NO_CONFIG))

    def test_spec_is_strict(self):
        for bad in ("acme/queue", "acme/queue#", "acme/queue#x", "acme#1", "a/b/c#1",
                    "acme/queue#1\nx", "https://example.invalid/acme/queue/issues/1",
                    "acme/qu eue#1", "acme/queue#1;rm"):
            self.assertIsNone(bt.resolve_spec(bad, NO_CONFIG), bad)
        self.assertEqual(bt.resolve_spec(" acme/queue#1 ", NO_CONFIG), "acme/queue#1",
                         "surrounding whitespace is trimmed, nothing else")
        self.assertEqual(bt.resolve_spec("A-b_c.d/E.f-g_h#42", NO_CONFIG),
                         "A-b_c.d/E.f-g_h#42")

    def test_config_path(self):
        self.assertEqual(bt.config_path({"XDG_CONFIG_HOME": "/x/cfg"}),
                         Path("/x/cfg/swarm-hive/todo"))
        self.assertEqual(bt.config_path({"MUSEHIVE_TODO_CONFIG": "/y/todo"}),
                         Path("/y/todo"))


class ListTest(unittest.TestCase):
    def test_unconfigured_is_a_clean_unavailable_without_gh(self):
        for argv in (["list", "--hive-json"], ["list", "--issue", "bad", "--hive-json"]):
            gh = FakeGh()
            code, out, _ = cli(argv, gh)
            data = json.loads(out)
            self.assertEqual(code, 0)
            self.assertEqual({k: data[k] for k in ("status", "configured", "needs_you")},
                             {"status": "unavailable", "configured": False,
                              "needs_you": []})
            self.assertIsInstance(data["observed_at"], str)
            self.assertEqual(gh.calls, [])

    def test_list_is_read_only_and_emits_only_active_items(self):
        gh = FakeGh(body_of(
            "- [ ] [pr-38] [2026-03-19] (~15m) 审 PR — [打开](https://example.invalid/pr/38)",
            "- [x] [done] [2026-03-19] 做完了", "- [ ] [bare] [2026-03-18] 只有标题",
            "- [ ] [late] [2026-03-01] 活跃区里已过期",
            "<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>", "",
            "- [ ] [stale] [2026-01-01] 冰层", "", "</details>"))
        code, out, _ = cli(["list", "--issue", SPEC, "--hive-json"], gh)
        data = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(gh.calls, [(VIEW, None)], "list makes exactly one read")
        self.assertEqual((data["status"], data["configured"], data["count"], data["url"]),
                         ("ok", True, 2, ISSUE_URL))
        self.assertEqual(data["needs_you"], [
            {"id": "todo-pr-38", "source": "todo", "board": SPEC, "block_key": "pr-38",
             "title": "pr-38 · 2026-03-19 · ~15m", "reason": "审 PR",
             "url": "https://example.invalid/pr/38", "observed_at": data["observed_at"]},
            {"id": "todo-bare", "source": "todo", "board": SPEC, "block_key": "bare",
             "title": "bare · 2026-03-18", "reason": "只有标题",
             "url": ISSUE_URL, "observed_at": data["observed_at"]}])

    def test_list_caps_at_twelve(self):
        gh = FakeGh(body_of(*[f"- [ ] [k{i}] [2026-03-19] 第 {i} 件" for i in range(20)]))
        data = json.loads(cli(["list", "--issue", SPEC, "--hive-json"], gh)[1])
        self.assertEqual(data["count"], 20)
        self.assertEqual([n["block_key"] for n in data["needs_you"]],
                         [f"k{i}" for i in range(12)])

    def test_closed_issue_lists_nothing(self):
        gh = FakeGh("- [ ] [a] [2026-03-19] 还在\n", state="CLOSED")
        code, out, _ = cli(["list", "--issue", SPEC, "--hive-json"], gh)
        data = json.loads(out)
        self.assertEqual((code, data["status"], data["configured"], data["count"],
                          data["url"], data["needs_you"]),
                         (0, "ok", True, 0, None, []))
        self.assertEqual(gh.calls, [(VIEW, None)])

    def test_gh_failure_exits_non_zero_so_the_hive_keeps_its_last_list(self):
        gh = FakeGh(fail=["issue", "view"])
        code, out, _ = cli(["list", "--issue", SPEC, "--hive-json"], gh)
        self.assertEqual(code, 1)
        self.assertEqual((json.loads(out)["status"], json.loads(out)["needs_you"]),
                         ("error", []))

    def test_spec_from_env_and_plain_list(self):
        gh = FakeGh("- [ ] [a] [2026-03-19] 一件事\n")
        code, out, _ = cli(["list"], gh, env={**NO_CONFIG, "MUSEHIVE_TODO_ISSUE": SPEC})
        self.assertEqual((code, out), (0, "a · 2026-03-19 · 一件事\n"))


class WriteTest(unittest.TestCase):
    def test_add_puts_the_item_on_top_and_edits_once(self):
        gh = FakeGh("- [ ] [old] [2026-03-18] 旧的\n")
        code, out, _ = cli(["add", "--issue", SPEC, "--key", "new", "--min", "15",
                            "--url", "https://example.invalid/x", "新的", "一件事"], gh)
        self.assertEqual(code, 0)
        self.assertIn("updated", out)
        self.assertEqual(gh.calls[0], (VIEW, None))
        self.assertEqual(gh.writes, [(
            ["issue", "edit", "1", "--repo", "acme/queue", "--body-file", "-"],
            body_of("- [ ] [new] [2026-03-20] (~15m) 新的 一件事"
                    " — [打开](https://example.invalid/x)",
                    "- [ ] [old] [2026-03-18] 旧的"))])

    def test_add_archives_ticked_items_into_a_new_monthly_comment(self):
        gh = FakeGh(body_of("- [x] [done] [2026-03-19] 做完了",
                            "- [ ] [keep] [2026-03-19] 留着"))
        code, out, _ = cli(["add", "--issue", SPEC, "--key", "new", "新的"], gh)
        self.assertEqual(code, 0)
        self.assertIn("archived 1", out)
        names = [c[0][:2] for c in gh.calls]
        self.assertEqual(names, [["issue", "view"], ["api", "--paginate"],
                                 ["issue", "comment"], ["issue", "edit"]],
                         "the archive is written before the body")
        self.assertEqual(gh.named("api")[0][0],
                         ["api", "--paginate", "repos/acme/queue/issues/1/comments"])
        argv, stdin = gh.named("issue", "comment")[0]
        self.assertEqual(argv, ["issue", "comment", "1", "--repo", "acme/queue",
                                "--body-file", "-"])
        self.assertEqual(stdin, HEAD_03 + "- ✅ 2026-03-20 [done] [2026-03-19] 做完了\n")
        self.assertEqual(gh.named("issue", "edit")[0][1],
                         body_of("- [ ] [new] [2026-03-20] 新的",
                                 "- [ ] [keep] [2026-03-19] 留着"))

    def test_existing_monthly_comment_is_patched_across_pages(self):
        old = "- ✅ 2026-03-02 [a] [2026-03-01] 早先\r\n\r\n手写备注\r\n"
        pages = [[{"id": 11, "body": "闲聊"},
                  {"id": 12, "body": HEAD_03.replace("2026-03", "2026-02")
                   + "- ✅ 2026-02-01 [x] [2026-01-31] 上月\n"}],
                 [{"id": 13, "body": HEAD_03.replace("\n", "\r\n") + old}]]
        gh = FakeGh("- [X] [done] [2026-03-19] 做完了\n", pages=pages)
        code, _, _ = cli(["sync", "--issue", SPEC], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.named("issue", "comment"), [])
        argv, stdin = gh.named("api", "-X")[0]
        self.assertEqual(argv, ["api", "-X", "PATCH",
                                "repos/acme/queue/issues/comments/13", "--input", "-"])
        self.assertEqual(json.loads(stdin), {"body": HEAD_03
                                             + "- ✅ 2026-03-20 [done] [2026-03-19] 做完了\n"
                                             "- ✅ 2026-03-02 [a] [2026-03-01] 早先\n\n"
                                             "手写备注\n"})
        self.assertEqual(gh.named("issue", "edit")[0][1], "_当前暂无待办，全部清空。_\n")

    def test_comment_without_the_marker_is_never_edited(self):
        """A heading alone does not make a comment ours, whoever wrote it."""
        pages = [[{"id": 21, "body": "## ✅ 已完成归档 (2026-03)\n\n老板自己记的总结\n"},
                  {"id": 22, "body": "引用一下 `<!-- boss-todo-archive:2026-03 -->` 这个标记"},
                  {"id": 23, "body": HEAD_03.replace("2026-03", "2026-02") + "- 上月\n"}]]
        gh = FakeGh("- [x] [done] [2026-03-19] 做完了\n", pages=pages)
        code, _, _ = cli(["sync", "--issue", SPEC], gh)
        self.assertEqual(code, 0)
        self.assertEqual(gh.named("api", "-X"), [], "nobody's comment is patched")
        self.assertEqual(gh.named("issue", "comment")[0][1],
                         HEAD_03 + "- ✅ 2026-03-20 [done] [2026-03-19] 做完了\n")

    def test_retry_after_a_failed_body_write_archives_once(self):
        """The archive went out, the body edit failed, the next run is a day later."""
        gh = FakeGh("- [x] [done] [2026-03-19] 做完了\n", fail=["issue", "edit"])
        self.assertNotEqual(cli(["sync", "--issue", SPEC], gh)[0], 0)
        written = gh.named("issue", "comment")[0][1]
        retry = FakeGh("- [x] [done] [2026-03-19] 做完了\n",
                       pages=[[{"id": 31, "body": written}]])
        code, _, _ = cli(["sync", "--issue", SPEC], retry, today=date(2026, 3, 21))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(retry.named("api", "-X")[0][1]), {"body": written})
        self.assertEqual(retry.named("issue", "edit")[0][1], "_当前暂无待办，全部清空。_\n")

    def test_huge_duration_breaks_neither_list_nor_sync(self):
        body = f"- [ ] [k] [2026-03-19] (~{'9' * 5000}m) 手滑\n- [ ] [b] [2026-03-19] 正常\n"
        code, out, err = cli(["list", "--issue", SPEC, "--hive-json"], FakeGh(body))
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([n["block_key"] for n in json.loads(out)["needs_you"]],
                         ["k", "b"])
        gh = FakeGh(body)
        code, _, err = cli(["sync", "--issue", SPEC], gh)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("- [ ] [b] [2026-03-19] 正常", gh.writes[0][1].splitlines())

    def test_without_fcntl_writes_run_unlocked(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(bt, "fcntl", None):
            lock = Path(td) / "boss_todo.lock"
            gh = FakeGh()
            code, _, _ = cli(["add", "--issue", SPEC, "--key", "k", "标题"], gh,
                             env={**NO_CONFIG, "MUSEHIVE_TODO_LOCK": str(lock)})
            self.assertEqual((code, len(gh.writes), lock.exists()), (0, 1, False))

    def test_sync_writes_nothing_when_nothing_changed(self):
        gh = FakeGh("- [ ] [a] [2026-03-19] 一件事\r\n")
        code, out, _ = cli(["sync", "--issue", SPEC], gh)
        self.assertEqual((code, gh.calls), (0, [(VIEW, None)]))
        self.assertIn("no change", out)

    def test_sync_folds_stale_items(self):
        gh = FakeGh("- [ ] [a] [2026-03-01] 很久了\n")
        code, _, _ = cli(["sync", "--issue", SPEC, "--stale-days", "7"], gh)
        self.assertEqual(code, 0)
        self.assertEqual([c[0][:2] for c in gh.writes], [["issue", "edit"]])
        self.assertIn("<details><summary>🧊 超过 7 天未动（可忽略或重激活）</summary>",
                      gh.writes[0][1])

    def test_unconfigured_add_and_sync_fail_without_touching_gh(self):
        for argv in (["add", "--key", "k", "标题"], ["sync"],
                     ["sync", "--issue", "not-a-spec"]):
            gh = FakeGh()
            code, out, err = cli(argv, gh)
            self.assertNotEqual(code, 0, argv)
            self.assertEqual((out, gh.calls), ("", []), argv)
            self.assertEqual(len(err.strip().splitlines()), 1, "one concise line")

    def test_bad_input_and_closed_issue_never_write(self):
        cases = [(["add", "--issue", SPEC, "--key", "k", "--url", "javascript:x", "t"],
                  "OPEN"),
                 (["add", "--issue", SPEC, "--key", "[]", "t"], "OPEN"),
                 (["add", "--issue", SPEC, "--key", "a b", "t"], "OPEN"),
                 (["add", "--issue", SPEC, "--key", "k" * 41, "t"], "OPEN"),
                 (["add", "--issue", SPEC, "--key", "k", "--min", "0", "t"], "OPEN"),
                 (["add", "--issue", SPEC, "--key", "k", "t"], "CLOSED"),
                 (["sync", "--issue", SPEC], "CLOSED")]
        for argv, state in cases:
            gh = FakeGh("- [x] [a] [2026-03-19] 做完了\n", state=state)
            code, _, err = cli(argv, gh)
            self.assertNotEqual(code, 0, argv)
            self.assertEqual(gh.writes, [], argv)
            self.assertTrue(err.startswith("boss_todo: "), argv)

    def test_failed_archive_leaves_the_body_alone(self):
        gh = FakeGh("- [x] [a] [2026-03-19] 做完了\n", fail=["issue", "comment"])
        code, _, err = cli(["sync", "--issue", SPEC], gh)
        self.assertNotEqual(code, 0)
        self.assertEqual(gh.named("issue", "edit"), [])
        self.assertIn("boom", err)


HOLD_LOCK = """
import fcntl, sys
with open(sys.argv[1], "a") as handle:
    fcntl.flock(handle, fcntl.LOCK_EX)
    print("held", flush=True)
    sys.stdin.read()
"""


@unittest.skipUnless(bt.fcntl, "fcntl needed for the write lock")
class LockTest(unittest.TestCase):
    ADD = ["add", "--issue", SPEC, "--key", "new", "新的"]

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.lock = Path(td.name) / "state" / "muse-swarm" / "boss_todo.lock"
        self.env = {**NO_CONFIG, "MUSEHIVE_TODO_LOCK": str(self.lock)}

    def free(self):
        """Whether another open file could take the lock right now."""
        with open(self.lock, "a") as probe:
            try:
                bt.fcntl.flock(probe, bt.fcntl.LOCK_EX | bt.fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    def test_lock_path(self):
        self.assertEqual(bt.lock_path({"XDG_STATE_HOME": "/x/state"}),
                         Path("/x/state/muse-swarm/boss_todo.lock"))
        self.assertEqual(bt.lock_path({}),
                         Path.home() / ".local/state/muse-swarm/boss_todo.lock")
        self.assertEqual(bt.lock_path({"XDG_STATE_HOME": "/x/state",
                                       "MUSEHIVE_TODO_LOCK": "/y/lock"}), Path("/y/lock"))

    def test_read_sweep_and_edit_all_run_under_the_lock(self):
        test, held = self, []

        class Probing(FakeGh):
            def __call__(self, argv, stdin=None):
                held.append((argv[:2], test.free()))
                return super().__call__(argv, stdin)

        for argv in (self.ADD, ["sync", "--issue", SPEC]):
            held.clear()
            gh = Probing("- [x] [done] [2026-03-19] 做完了\n")
            self.assertEqual(cli(argv, gh, env=self.env)[0], 0)
            self.assertEqual(held, [(["issue", "view"], False),
                                    (["api", "--paginate"], False),
                                    (["issue", "comment"], False),
                                    (["issue", "edit"], False)],
                             "nobody else could take the lock during any gh call")
            self.assertTrue(self.free(), "released once the command is over")

    def test_lock_is_released_when_the_write_fails(self):
        gh = FakeGh("- [x] [done] [2026-03-19] 做完了\n", fail=["issue", "edit"])
        self.assertNotEqual(cli(self.ADD, gh, env=self.env)[0], 0)
        self.assertTrue(self.free())

    def test_a_writer_waits_for_another_process_and_then_reads_its_result(self):
        self.lock.parent.mkdir(parents=True)
        holder = subprocess.Popen([sys.executable, "-c", HOLD_LOCK, str(self.lock)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.stdin.close)
        self.assertEqual(holder.stdout.readline(), "held\n")
        gh = FakeGh("- [ ] [old] [2026-03-18] 旧的\n")
        waiter = threading.Thread(target=cli, args=(self.ADD, gh, self.env), daemon=True)
        waiter.start()
        waiter.join(0.3)
        self.assertTrue(waiter.is_alive(), "blocked on the other process's lock")
        self.assertEqual(gh.calls, [], "not even the read happens before the lock")
        gh.issue["body"] = "- [ ] [theirs] [2026-03-20] 对方刚写的\n"   # the holder's write
        holder.stdin.close()
        waiter.join(10)
        self.assertFalse(waiter.is_alive())
        self.assertEqual(gh.writes[0][1], body_of("- [ ] [new] [2026-03-20] 新的",
                                                  "- [ ] [theirs] [2026-03-20] 对方刚写的"))

    def test_list_takes_no_lock(self):
        code, _, _ = cli(["list", "--issue", SPEC], FakeGh(), env=self.env)
        self.assertEqual((code, self.lock.exists()), (0, False))

    def test_unusable_lock_file_fails_before_any_gh_call(self):
        blocker = self.lock.parent.parent
        blocker.write_text("a file where the directory should be", encoding="utf-8")
        gh = FakeGh()
        code, _, err = cli(self.ADD, gh, env=self.env)
        self.assertEqual((code, gh.calls), (2, []))
        self.assertTrue(err.startswith("boss_todo: cannot open the lock file"))


class HiveSeamTest(unittest.TestCase):
    CARD = {"id": "todo-k", "source": "todo", "board": SPEC, "block_key": "k",
            "title": "k · 2026-03-19", "reason": "看 /home/somebody/notes",
            "url": ISSUE_URL, "observed_at": "2026-03-20T10:00:00+00:00"}

    def collect(self, payload, script=SCRIPT):
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            return json.dumps(payload)
        return hive.collect_todo({"todo_script": script, "run": run}), calls

    def test_summary_is_allowlisted_and_does_not_flood_needs_you(self):
        out, calls = self.collect({"status": "ok", "configured": True, "count": 4,
                                   "url": ISSUE_URL, "needs_you": [self.CARD]})
        self.assertEqual(calls, [[sys.executable, str(SCRIPT), "list", "--hive-json"]])
        self.assertEqual(out, {"status": "ok", "configured": True, "count": 4,
                               "url": ISSUE_URL})
        self.assertNotIn("needs_you", out)
        # Fallback count from needs_you length and drop non-http(s) URLs
        bad, _ = self.collect({"status": "ok", "url": "javascript:alert(1)",
                               "needs_you": [self.CARD, "junk"]})
        self.assertEqual(bad, {"status": "ok", "configured": True, "count": 1, "url": None})

    def test_unavailable_paths_never_raise(self):
        idle = {"status": "unavailable", "configured": False, "count": 0, "url": None}
        self.assertEqual(self.collect({"status": "unavailable", "configured": False,
                                       "needs_you": [self.CARD]})[0], idle)
        self.assertEqual(self.collect(["not", "a", "dict"])[0], idle)
        for script in (None, "", REPO / "scripts" / "no_such_boss_todo.py"):
            out, calls = self.collect({"status": "ok", "count": 1, "url": ISSUE_URL}, script)
            self.assertEqual((out, calls), (idle, []), script)
        self.assertEqual(hive.collect_todo({}), idle)

    def test_registered_in_live_and_demo(self):
        self.assertEqual(hive.default_ctx(env={})["todo_script"], SCRIPT)
        live = hive.live_cache()
        self.addCleanup(live.close)
        src = live.sources["todo"]
        self.assertIs(src.fn, hive.collect_todo)
        self.assertEqual((src.ttl, src.pool), (hive.BOARD_TTL, "slow"))
        demo = hive.live_cache(demo=True)
        self.addCleanup(demo.close)
        self.assertIn("todo", demo.sources)
        self.assertIs(demo.sources["todo"].fn, hive._demo_todo)

    def test_summary_reaches_payload_without_flooding_needs_you(self):
        for payload, status, want_count, want_url in (
                ({"status": "ok", "configured": True, "count": 3, "url": ISSUE_URL,
                  "needs_you": [self.CARD]}, "ok", 3, ISSUE_URL),
                ({"status": "unavailable", "needs_you": []}, "unavailable", 0, None)):
            ctx = {"todo_script": SCRIPT, "run": lambda argv, timeout: json.dumps(payload)}
            cache = hive.HiveCache({"todo": {"fn": hive.collect_todo, "ttl": 60,
                                             "pool": "fast"}}, ctx=ctx)
            self.addCleanup(cache.close)
            data = cache.get()
            self.assertEqual(data["sources"]["todo"]["status"], status)
            self.assertEqual(data["needs_you"], [],
                             "boss to-do items must not duplicate into Needs-You dock")
            self.assertEqual((data["todo"]["count"], data["todo"]["url"]),
                             (want_count, want_url))

    def test_real_script_unconfigured_through_the_seam(self):
        """The shipped script, run as the hive runs it, with no issue configured:
        it answers before any `gh` call, so this stays offline."""
        def run(argv, timeout):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  env={**NO_CONFIG, "PATH": ""})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["status"], "unavailable")
            return proc.stdout
        self.assertEqual(hive.collect_todo({"todo_script": SCRIPT, "run": run}),
                         {"status": "unavailable", "configured": False, "count": 0, "url": None})


TODO_UI_CHECKS = r"""
const walk = (n, f) => {
  if (n && typeof n === 'object') { f(n); (n.children || []).forEach(c => walk(c, f)); }
};
const links = root => {
  const out = [];
  walk(root, n => { if (typeof n.href === 'string') out.push(n.href); });
  return out;
};
const todo = { status: 'ok', configured: true, count: 4, url: 'https://example.invalid/i/183' };
const noProj = { status: 'unavailable', configured: false, projects: [] };
assert.strictEqual(api.getLang(), 'en');
api.renderProjects({ projects: noProj, todo });
assert.strictEqual(api.projectsPanel().hidden, false);
assert.match(api.projectsPanel().textContent, /Boss to-do \(4\) ↗/);
assert.deepStrictEqual(links(api.projectsPanel()), ['https://example.invalid/i/183']);
api.setLang('zh');
api.renderProjects({ projects: noProj, todo });
assert.match(api.projectsPanel().textContent, /老板待办 \(4\) ↗/);
assert.deepStrictEqual(links(api.projectsPanel()), ['https://example.invalid/i/183']);
api.renderProjects({ projects: noProj, todo: { ...todo, url: 'javascript:alert(1)' } });
assert.strictEqual(api.projectsPanel().hidden, true);
assert.deepStrictEqual(links(api.projectsPanel()), [], 'a non-http todo URL must never become a link');
console.log('todo checks passed');
"""


@unittest.skipUnless(shutil.which("node"), "node needed for the DOM-stub harness")
class TodoUiTest(unittest.TestCase):
    def test_todo_card_has_badge_and_http_link_only(self):
        stubs, marker, _ = test_hive.HIVE_UI_HARNESS.partition("const calm")
        self.assertTrue(marker, "the DOM stubs in test_hive.py moved")
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(stubs + TODO_UI_CHECKS, encoding="utf-8")
            out = subprocess.run(["node", str(harness), str(REPO / "index.html")],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("todo checks passed", out.stdout)


class BucketsAndSupersedesTest(unittest.TestCase):
    def test_project_and_bucket_roundtrip_and_idempotency(self):
        p = bt.parse_body("> 唯一待办真源\n\n- [ ] [legacy] [2026-03-19] [WIP] Fix Things\n")
        p = bt.upsert_item(p, "rev-1", "审稿 v2", TODAY, minutes=20,
                           project="Alpha", kind="review")
        p = bt.upsert_item(p, "ext-1", "发合作方邮件", TODAY, minutes=3,
                           project="beta", kind="external")
        p = bt.upsert_item(p, "unb-1", "[Draft] 拍板方向", TODAY, minutes=2,
                           project="alpha", kind="unblock")
        body, archived = bt.sweep_and_render(p, TODAY)
        self.assertEqual(archived, [])
        # Strict priority order: unblock -> external -> review -> untagged
        positions = [body.index(h) for h in (
            bt.KIND_HEADS["unblock"],
            bt.KIND_HEADS["external"],
            bt.KIND_HEADS["review"],
            bt.OTHER_KIND_HEAD,
        )]
        self.assertEqual(positions, sorted(positions))
        self.assertIn("- [ ] [unb-1] [2026-03-20] [@alpha] (~2m) [Draft] 拍板方向", body)
        self.assertIn("- [ ] [rev-1] [2026-03-20] [@alpha] (~20m) 审稿 v2", body)
        self.assertIn("- [ ] [legacy] [2026-03-19] [WIP] Fix Things", body)
        # Re-parsing preserves bracket-prefixed titles verbatim and stays 100% idempotent
        reparsed = bt.parse_body(body)
        self.assertEqual(reparsed.other, ())
        by_key = {i.key: i for i in reparsed.items}
        self.assertIsNone(by_key["legacy"].project)
        self.assertEqual(by_key["legacy"].title, "[WIP] Fix Things")
        self.assertEqual(by_key["unb-1"].project, "alpha")
        self.assertEqual(by_key["unb-1"].title, "[Draft] 拍板方向")
        body2, archived2 = bt.sweep_and_render(reparsed, TODAY)
        self.assertEqual(body2, body)
        self.assertEqual(archived2, [])

    def test_supersedes_and_retire_archive_cleanly(self):
        initial = body_of(
            "- [ ] [v0-draft] [2026-03-18] [@alpha] (~15m) 审 v0 草稿",
            "- [ ] [old-scout] [2026-03-18] [@alpha] (~5m) 拍板调研",
            "- [ ] [keep-me] [2026-03-19] [@beta] (~3m) 分享 Drive",
        )
        gh = FakeGh(body=initial)
        code, out, err = cli([
            "add", "--issue", SPEC, "--key", "v2-final", "--project", "alpha",
            "--kind", "review", "--supersedes", "v0-draft,old-scout",
            "--min", "20", "审 v2 终稿",
        ], gh)
        self.assertEqual(code, 0, err)
        self.assertIn("archived 2", out)
        # Archive comment written before issue body edit
        self.assertEqual(gh.writes[0][0][:2], ["api", "--paginate"])
        self.assertEqual(gh.writes[1][0][:2], ["issue", "comment"])
        self.assertIn("↪ superseded by v2-final", gh.writes[1][1])
        self.assertIn("[v0-draft]", gh.writes[1][1])
        self.assertIn("[old-scout]", gh.writes[1][1])
        new_body = gh.writes[2][1]
        self.assertIn("[v2-final]", new_body)
        self.assertIn("[keep-me]", new_body)
        self.assertNotIn("[v0-draft]", new_body)
        self.assertNotIn("[old-scout]", new_body)

        # Now retire keep-me explicitly via CLI
        gh2 = FakeGh(body=new_body)
        code2, out2, err2 = cli([
            "retire", "--issue", SPEC, "--key", "keep-me",
            "--reason", "PR #15 merged",
        ], gh2)
        self.assertEqual(code2, 0, err2)
        self.assertIn("archived 1", out2)
        self.assertIn("↪ PR #15 merged", gh2.writes[1][1])
        self.assertNotIn("[keep-me]", gh2.writes[2][1])

    def test_archive_dedup_ignores_note_differences(self):
        first = bt.archive_body(
            "",
            [bt.Item("k1", date(2026, 3, 18), "旧任务", archive_note="retired")],
            TODAY,
        )
        # Re-archiving same item with a different note or plain tick must not double it
        second = bt.archive_body(
            first,
            [
                bt.Item("k1", date(2026, 3, 18), "旧任务", archive_note="superseded by k2"),
                bt.Item("k1", date(2026, 3, 18), "旧任务"),
            ],
            date(2026, 3, 21),
        )
        self.assertEqual(second, first)

    def test_rejects_self_supersede_missing_keys_and_bad_project(self):
        p = bt.parse_body("- [ ] [open-1] [2026-03-19] 在队项\n")
        with self.assertRaises(bt.TodoError):
            bt.upsert_item(p, "same", "x", TODAY, supersedes=["same"])
        with self.assertRaises(bt.TodoError):
            bt.upsert_item(p, "new-1", "x", TODAY, supersedes=["typo"])
        with self.assertRaises(bt.TodoError):
            bt.retire_items(p, ["typo"])
        with self.assertRaises(bt.TodoError):
            bt.upsert_item(p, "k", "x", TODAY, project="bad space")
        with self.assertRaises(bt.TodoError):
            bt.upsert_item(p, "k", "x", TODAY, kind="bogus")

    def test_hive_items_prioritize_unblock_and_expose_project_kind(self):
        body = body_of(
            bt.KIND_HEADS["review"],
            "- [ ] [r1] [2026-03-20] [@alpha] (~20m) 审论文",
            bt.KIND_HEADS["unblock"],
            "- [ ] [u1] [2026-03-19] [@beta] (~2m) 放行实验批次",
        )
        cards = bt.hive_items(bt.parse_body(body), SPEC, ISSUE_URL, TODAY, 7, "2026-03-20T09:00:00Z")
        self.assertEqual([c["block_key"] for c in cards], ["u1", "r1"])
        self.assertEqual(cards[0]["project"], "beta")
        self.assertEqual(cards[0]["kind"], "unblock")
        self.assertTrue(cards[0]["title"].startswith("beta · u1"))


if __name__ == "__main__":
    unittest.main()
