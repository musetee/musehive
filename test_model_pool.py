"""scripts/model_pool.py: the router's config rules, https allowlist, zero path
leak, command line, the thin hive seam and the page card. Offline: no network,
only temporary files."""
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import hive
from scripts import model_pool as mp
import test_hive

REPO = Path(__file__).resolve().parent
SCRIPT = REPO / "scripts" / "model_pool.py"
GONE = {"status": "unavailable"}
ACTIVE = ["claude", "codex", "agy_gemini", "agy_claude"]


def cli(argv, env):
    out, err = io.StringIO(), io.StringIO()
    return mp.main(argv, env=env, out=out, err=err), out.getvalue(), err.getvalue()


def ids(payload):
    return [p["id"] for p in payload["active"]], [p["id"] for p in payload["unused"]]


class FileCase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.dir = Path(td.name)
        self.path = self.dir / "model-pool.json"
        self.env = {"MUSEHIVE_MODEL_POOL": str(self.path)}

    def load(self, data=None):
        if isinstance(data, bytes):
            self.path.write_bytes(data)
        elif data is not None:
            self.path.write_text(data if isinstance(data, str) else json.dumps(data),
                                 encoding="utf-8")
        return mp.hive_payload(env=self.env)


class UrlTest(unittest.TestCase):
    def test_only_https_addresses_pass(self):
        for url in ("https://claude.ai/settings/usage", "https://one.google.com",
                    "https://example.invalid:8443/a?b=1#c", "https://example.invalid?x=1"):
            self.assertEqual(mp.clean_url(url), url)
        for url in ("http://claude.ai", "javascript:alert(1)", "data:text/html,x",
                    "file:///etc/passwd", "//claude.ai", "HTTPS://claude.ai", "https://",
                    "https://user@evil.invalid", "https://u:p@evil.invalid/x",
                    "https://a.invalid/x y", "https://a.invalid/\x01", "https://a.invalid/\x7f",
                    "https://a.invalid/\u00a0", "https://a.invalid/\u202e",
                    'https://a.invalid/"x', " https://a.invalid", "https://a.invalid/\n",
                    "https://a.invalid/" + "x" * mp.MAX_URL, "", None, 5,
                    ["https://a.invalid"]):
            self.assertIsNone(mp.clean_url(url), url)


class PathTest(unittest.TestCase):
    def test_flag_then_env_then_xdg_then_home_and_only_the_first_two_are_named(self):
        env = {"MUSEHIVE_MODEL_POOL": "/e/pool.json", "XDG_CONFIG_HOME": "/x"}
        tail = Path("swarm-hive", "model-pool.json")
        self.assertEqual(mp.config_path("/f/p.json", env), (Path("/f/p.json"), True))
        self.assertEqual(mp.config_path(None, env), (Path("/e/pool.json"), True))
        self.assertEqual(mp.config_path("", env), (Path(""), True))
        self.assertEqual(mp.config_path(None, {"XDG_CONFIG_HOME": "/x", "MUSEHIVE_MODEL_POOL": ""}),
                         (Path("/x") / tail, False))
        self.assertEqual(mp.config_path(None, {}), (Path.home() / ".config" / tail, False))


# The viewer's own caps (file size, pool count): tighter than the router on purpose.
VIEWER_ONLY = ("pools 超过 24 项", "配置文件超过 256 KB")


def error(reason):
    return {"status": "error", "configured": True, "source": "config",
            "floors": {"r5h": 5.0, "r7d": 5.0}, "reason": reason, "active": [], "unused": []}


class DefaultsTest(FileCase):
    """Built-in defaults: only when no path was named and the default file is absent."""

    def setUp(self):
        super().setUp()
        self.xdg = {"XDG_CONFIG_HOME": str(self.dir)}       # nothing named
        self.default = self.dir / "swarm-hive" / "model-pool.json"

    def test_no_named_path_and_no_default_file_gives_the_built_in_public_pools(self):
        out = mp.hive_payload(env=self.xdg)
        self.assertEqual(set(out), {"status", "configured", "source", "floors",
                                    "active", "unused"})
        self.assertEqual((out["status"], out["configured"], out["source"]),
                         ("ok", False, "builtin"))
        self.assertEqual(out["floors"], {"r5h": 5.0, "r7d": 5.0}, "the router's floors")
        self.assertEqual(ids(out), (ACTIVE, ["devin"]))
        for p in out["active"] + out["unused"]:
            self.assertEqual(tuple(p), mp.FIELDS)
            self.assertTrue(p["url"].startswith("https://"), p)
        self.assertEqual((out["active"][0]["model"], out["active"][1]["model"]),
                         ("fable", "gpt-6.2-astra"))

    def test_the_default_file_is_read_when_it_is_there(self):
        self.default.parent.mkdir()
        self.default.write_text('{"version": 1, "pools": [{"id": "solo"}]}', encoding="utf-8")
        out = mp.hive_payload(env=self.xdg)
        self.assertEqual((out["status"], out["source"], ids(out)), ("ok", "config", (["solo"], [])))

    def test_a_named_path_that_is_missing_is_an_error_never_the_defaults(self):
        missing = str(self.dir / "typo.json")
        for flag, env in ((missing, {}), (None, {"MUSEHIVE_MODEL_POOL": missing}),
                          (missing, self.env), ("", {})):
            out = mp.hive_payload(flag, {**self.xdg, **env})
            self.assertEqual(out, error("显式配置文件不存在" if flag != "" else
                                        "配置文件读不了（IsADirectoryError）"), (flag, env))

    def test_a_default_path_that_is_there_but_unusable_is_an_error(self):
        self.default.parent.mkdir()
        self.default.symlink_to(self.dir / "nowhere.json")      # dangling link: lstat finds it
        self.assertEqual(mp.hive_payload(env=self.xdg), error("配置文件读不了（FileNotFoundError）"))
        self.default.unlink()
        self.default.mkdir()
        self.assertEqual(mp.hive_payload(env=self.xdg), error("配置文件读不了（IsADirectoryError）"))

    @unittest.skipIf(os.geteuid() == 0, "root may look into any folder")
    def test_a_default_path_that_may_not_be_looked_at_is_not_absent(self):
        self.default.parent.mkdir()
        self.default.parent.chmod(0)
        self.addCleanup(self.default.parent.chmod, 0o700)
        self.assertEqual(mp.hive_payload(env=self.xdg), error("配置文件读不了（PermissionError）"))


class ConfigTest(FileCase):
    CONFIG = {"version": 1, "floors": {"r5h": 15}, "note": "ignored", "pools": [
        {"id": " Codex ", "enabled": False},
        {"id": "lab", "label": "Lab\u0000 pool\n", "vendor": "ACME", "client": " Lab-CLI ",
         "family": "OpenAI", "model": "m-1", "roles": [" Judge ", "SCOUT"],
         "url": "http://lab.invalid", "token": "secret"},
        {"id": "claude", "url": "javascript:alert(1)"}]}

    def test_pools_are_cleaned_and_split_by_enabled(self):
        out = self.load(self.CONFIG)
        self.assertEqual((out["status"], out["configured"], out["source"]),
                         ("ok", True, "config"))
        self.assertEqual(out["floors"], {"r5h": 15.0, "r7d": 5.0})
        self.assertEqual(ids(out), (["lab", "claude"], ["codex"]))
        lab, claude = out["active"]
        self.assertEqual(lab, {"id": "lab", "label": "Lab pool", "vendor": "acme",
                               "client": "lab-cli", "family": "openai", "model": "m-1",
                               "roles": ["judge", "scout"], "enabled": True, "url": None})
        self.assertIsNone(claude["url"], "a refused url is not replaced by the default")
        self.assertEqual(claude["model"], "fable")
        self.assertEqual(out["unused"][0], {**mp.DEFAULT_POOLS[1], "enabled": False})
        self.assertNotIn("secret", json.dumps(out))

    def test_pools_and_floors_are_optional(self):
        out = self.load({"version": 1})
        self.assertEqual((out["configured"], out["floors"]), (True, mp.FLOORS))
        self.assertEqual(ids(out), (ACTIVE, ["devin"]))
        self.assertEqual(ids(self.load({"version": 1, "pools": []})), ([], []))

    def test_floors_take_any_finite_number_from_0_to_100(self):
        for val in (0, 100, 12.5):
            out = self.load({"version": 1, "floors": {"r5h": val, "r7d": val}})
            self.assertEqual(out["floors"], {"r5h": float(val), "r7d": float(val)})

    def test_accepts_and_refuses_exactly_what_the_router_does(self):
        """The same files through muse-swarm's route.py (it sits beside the status
        script the hive already finds), when it is on this machine."""
        status_py = hive.find_status_script({})
        route_py = status_py.with_name("route.py") if status_py else None
        if not route_py or not route_py.is_file():
            self.skipTest("muse-swarm route.py is not on this machine")
        spec = importlib.util.spec_from_file_location("route_contract", route_py)
        route = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(route)
        self.assertEqual(mp.FLOORS, {"r5h": route.FLOOR_5H, "r7d": route.FLOOR_7D})
        self.assertEqual(mp.DEFAULT_POOLS, route.DEFAULT_POOLS)
        keys = ("id", "client", "family", "vendor", "roles", "enabled")
        texts = [json.dumps(self.CONFIG), '{"version": 1}', '{"version": 1, "pools": []}',
                 '{"version": 1, "floors": {"r5h": 0, "r7d": 100}}',
                 *(t for t, why in BrokenFileTest.BROKEN.items()
                   if isinstance(t, str) and len(t) < 1000 and why not in VIEWER_ONLY)]
        for text in texts:
            mine = self.load(text)
            try:
                theirs = route.load_pool_config(env=self.env)
            except route.PoolConfigError:
                theirs = None
            self.assertEqual(mine["status"], "ok" if theirs else "error", text)
            if theirs:
                self.assertEqual(mine["floors"], theirs["floors"], text)
                self.assertEqual([{k: p[k] for k in keys} for p in mine["active"] + mine["unused"]],
                                 [{k: p[k] for k in keys} for p in
                                  sorted(theirs["pools"], key=lambda p: not p["enabled"])], text)
        for flag, env in ((None, {"XDG_CONFIG_HOME": str(self.dir / "empty")}),
                          (str(self.dir / "typo.json"), {}),
                          (None, {"MUSEHIVE_MODEL_POOL": str(self.dir / "typo.json")})):
            try:
                theirs = route.load_pool_config(flag, env)["source"]
            except route.PoolConfigError:
                theirs = None
            mine = mp.hive_payload(flag, env)
            self.assertEqual((mine["status"], mine["source"]),
                             ("ok", "builtin") if theirs == "builtin" else ("error", "config"))


class BrokenFileTest(FileCase):
    BROKEN = {
        "{not json": "配置 JSON 语法错误",
        "[" * 100000: "配置 JSON 语法错误",
        "[1]": "配置须为 version 为 1 的 JSON 对象",
        '{"version": 2}': "配置须为 version 为 1 的 JSON 对象",
        '{"version": "1"}': "配置须为 version 为 1 的 JSON 对象",
        '{"version": 1, "floors": []}': "floors 须为对象",
        '{"version": 1, "floors": null}': "floors 须为对象",
        '{"version": 1, "floors": {"r5h": "10"}}': "floors.r5h 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r7d": NaN}}': "floors.r7d 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r7d": Infinity}}': "floors.r7d 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r5h": -Infinity}}': "floors.r5h 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r7d": true}}': "floors.r7d 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r5h": -0.1}}': "floors.r5h 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r7d": 100.5}}': "floors.r7d 须为 0–100 的有限数",
        '{"version": 1, "floors": {"r5h": 1e400}}': "floors.r5h 须为 0–100 的有限数",
        '{"version": 1, "pools": {}}': "pools 须为列表",
        '{"version": 1, "pools": null}': "pools 须为列表",
        '{"version": 1, "pools": ["x"]}': "pools[0] 须为对象",
        '{"version": 1, "pools": [{"id": "a"}, {"id": " "}]}': "pools[1].id 须为非空字符串",
        '{"version": 1, "pools": [{"id": 7}]}': "pools[0].id 须为非空字符串",
        '{"version": 1, "pools": [{"label": "x"}]}': "pools[0].id 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "client": ""}]}': "pools[0].client 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "client": null}]}': "pools[0].client 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "family": ["claude"]}]}':
            "pools[0].family 须为非空字符串",
        '{"version": 1, "pools": [{"id": "claude", "family": "  "}]}':
            "pools[0].family 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "roles": "worker"}]}': "pools[0].roles 须为列表",
        '{"version": 1, "pools": [{"id": "a", "roles": ["worker", " "]}]}':
            "pools[0].roles[1] 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "roles": [1]}]}':
            "pools[0].roles[0] 须为非空字符串",
        '{"version": 1, "pools": [{"id": "a", "enabled": "no"}]}': "pools[0].enabled 须为布尔值",
        '{"version": 1, "pools": [{"id": "a"}, {"id": "b"}, {"id": " A "}]}':
            "pools[2].id 与 pools[0].id 重复",
        json.dumps({"version": 1, "pools": [{"id": f"p{n}"} for n in range(25)]}):
            "pools 超过 24 项",
        b"\xff\xfe{}": "配置文件不是 UTF-8 文本",
        b" " * (mp.MAX_BYTES + 1): "配置文件超过 256 KB",
    }

    def test_a_broken_file_is_an_error_with_a_short_reason_and_no_pools(self):
        for text, why in self.BROKEN.items():
            self.assertEqual(self.load(text), error(why), text[:60])

    @unittest.skipIf(os.geteuid() == 0, "root reads any file")
    def test_an_unreadable_file_is_an_error_too(self):
        self.load({"version": 1})
        self.path.chmod(0)
        self.assertEqual(self.load(), error("配置文件读不了（PermissionError）"))

    def test_a_folder_at_a_named_path_is_an_error(self):
        self.path.mkdir()
        self.assertEqual(self.load(), error("配置文件读不了（IsADirectoryError）"))


class NoLeakTest(FileCase):
    """Neither a path nor a value from the file reaches the payload of a refused config."""
    SECRET = "/srv/private-lab/keys/pool-A"

    def bad_configs(self):
        pid, other = self.SECRET, {"id": "ok"}
        for pool in ({"id": pid, "enabled": "yes"}, {"id": pid, "roles": "worker"},
                     {"id": pid, "roles": [self.SECRET + "/role", 5]}, {"id": pid, "client": 5},
                     {"id": pid, "family": ""}, {"id": pid, "client": self.SECRET, "enabled": 0}):
            yield {"version": 1, "pools": [other, pool]}
        yield {"version": 1, "pools": [{"id": pid}, {"id": pid.upper()}]}
        yield {"version": 1, "floors": {"r5h": self.SECRET}}
        yield {"version": self.SECRET}

    def assert_clean(self, payload, also=(), card=None):
        """No needle anywhere in `payload`; no path character at all in the card's parts."""
        text = json.dumps(payload, ensure_ascii=False)
        for needle in (self.SECRET, self.SECRET.lower(), "private-lab", str(self.dir),
                       self.dir.name, self.path.name, str(Path.home()), *also):
            self.assertNotIn(needle, text)
        self.assertNotRegex(json.dumps(payload if card is None else card, ensure_ascii=False),
                            r"[/\\~]")

    def test_source_is_one_of_three_fixed_words(self):
        seen = {self.load()["source"], self.load({"version": 1})["source"],
                self.load("{not json")["source"], mp.hive_payload(env=self.env, demo=True)["source"],
                mp.hive_payload(env={"XDG_CONFIG_HOME": str(self.dir)})["source"]}
        self.assertEqual(seen, {"config", "builtin", "demo"})
        self.assertEqual(seen, set(mp.SOURCES))

    def test_a_reason_names_a_position_and_a_field_only(self):
        for config in self.bad_configs():
            out = self.load(config)
            self.assertEqual(out["status"], "error", config)
            self.assertRegex(out["reason"], r"^(pools(\[\d+\])?|floors|配置)[^/]*$")
            self.assert_clean(out)
        missing = self.dir / "sub" / "typo.json"
        for out in (mp.hive_payload(str(missing), {}),
                    mp.hive_payload(env={"MUSEHIVE_MODEL_POOL": str(missing)})):
            self.assertEqual(out["reason"], "显式配置文件不存在")
            self.assert_clean(out, ["typo", "sub"])

    def api_hive(self, env, flag=()):
        """The whole /api/hive payload, with the real script behind the real seam."""
        cache = hive.HiveCache({"model_pool": {"fn": hive.collect_model_pool, "ttl": 60,
                                               "pool": "fast"}},
                               ctx={"model_pool_script": SCRIPT, "run": hive.default_run,
                                    "model_pool_args": list(flag)})
        self.addCleanup(cache.close)
        with mock.patch.dict(os.environ, env):
            data = cache.get()
            for _ in range(100):
                if data["sources"]["model_pool"]["status"] != "collecting":
                    break
                time.sleep(0.1)
                data = cache.get()
        return data

    def test_api_hive_shows_no_path_and_no_config_value_for_a_refused_config(self):
        for config in self.bad_configs():
            self.load(config)
            data = self.api_hive(self.env)
            self.assertEqual(data["model_pool"]["status"], "error", config)
            self.assertEqual(data["model_pool"]["source"], "config")
            self.assert_clean(data, card=[data["model_pool"], data["sources"]["model_pool"]])
        missing = str(self.dir / "sub" / "typo.json")
        for env, flag in (({"MUSEHIVE_MODEL_POOL": missing}, ()), ({}, ("--config", missing))):
            data = self.api_hive(env, flag)
            self.assertEqual(data["model_pool"], error("显式配置文件不存在"))
            self.assertEqual(data["sources"]["model_pool"]["reason"], "显式配置文件不存在")
            self.assert_clean(data, ["typo", "sub"],
                              card=[data["model_pool"], data["sources"]["model_pool"]])

    def test_the_seam_lets_no_path_through_whatever_the_script_says(self):
        good = self.load()
        for source in ("~/.config/swarm-hive/model-pool.json", str(self.path), "model-pool.json",
                       "built-in defaults", None, ["config"]):
            self.assertEqual(hive.collect_model_pool(
                {"model_pool_script": SCRIPT, "run": lambda a, timeout: json.dumps(
                    {**good, "source": source})}), GONE, source)
        for reason in (f"{self.path}: bad", "~/x.json: bad", "C:\\x: bad", 5):
            out = hive.collect_model_pool({"model_pool_script": SCRIPT, "run": lambda a, timeout:
                                           json.dumps({**error("x"), "reason": reason})})
            self.assertEqual(out, error("配置有误"), reason)

        def boom(argv, timeout):
            raise subprocess.TimeoutExpired(argv, timeout)
        cache = hive.HiveCache({"model_pool": {"fn": hive.collect_model_pool, "ttl": 60,
                                               "pool": "fast"}},
                               ctx={"model_pool_script": SCRIPT, "run": boom})
        self.addCleanup(cache.close)
        data = cache.get()
        self.assertEqual(data["sources"]["model_pool"]["error"],
                         "RuntimeError: model pool script failed (TimeoutExpired)")
        self.assertNotIn(str(REPO), json.dumps(data))


class CliTest(FileCase):
    def test_hive_json_exits_zero_also_for_a_broken_file(self):
        self.load({"version": 1})
        code, out, err = cli(["--hive-json"], self.env)
        self.assertEqual((code, json.loads(out), err), (0, self.load(), ""))
        self.load("{not json")
        code, out, _ = cli(["--hive-json"], self.env)
        self.assertEqual((code, json.loads(out)["status"]), (0, "error"))

    def test_plain_listing_and_exit_two_for_a_broken_file(self):
        self.load({"version": 1})
        code, out, _ = cli([], self.env)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0],
                         "model pool · config · cooldown at or under 5h 5% / 7d 5%")
        self.assertRegex(out, r"(?m)^active \(4\)\n  claude +fable .*https://claude\.ai")
        self.assertRegex(out, r"(?m)^unused \(1\)\n  devin ")
        self.load("{not json")
        self.assertEqual(cli([], self.env),
                         (2, "", "model_pool: 配置 JSON 语法错误\n"))
        self.assertEqual(cli(["--config", str(self.dir / "typo.json")], {}),
                         (2, "", "model_pool: 显式配置文件不存在\n"))

    def test_config_flag_beats_the_environment_and_demo_reads_nothing(self):
        self.load("{not json")
        good = self.dir / "good.json"
        good.write_text('{"version": 1, "pools": [{"id": "solo"}]}', encoding="utf-8")
        _, out, _ = cli(["--hive-json", "--config", str(good)], self.env)
        self.assertEqual(ids(json.loads(out)), (["solo"], []))
        demo = json.loads(cli(["--hive-json", "--demo"], self.env)[1])
        self.assertEqual((demo["status"], demo["configured"], demo["source"], ids(demo)),
                         ("ok", False, "demo", (ACTIVE, ["devin"])))

    def test_the_shipped_script_only_reads(self):
        self.load(ConfigTest.CONFIG)
        before = (self.path.read_bytes(), self.path.stat().st_mtime_ns)
        proc = subprocess.run([sys.executable, str(SCRIPT), "--hive-json"], timeout=30,
                              capture_output=True, env={**self.env, "PATH": ""})
        self.assertEqual((proc.returncode, proc.stderr), (0, b""))
        self.assertEqual(json.loads(proc.stdout.decode("ascii")), self.load())
        self.assertEqual((self.path.read_bytes(), self.path.stat().st_mtime_ns), before)
        self.assertEqual([p.name for p in self.dir.iterdir()], ["model-pool.json"])
        source = SCRIPT.read_text(encoding="utf-8")
        self.assertNotRegex(source, r"\.write|open\([^)]*[\"'][wax+]|subprocess|urllib|"
                                    r"socket|unlink|remove|mkdir|rename")


class HiveSeamTest(FileCase):
    def collect(self, payload, script=SCRIPT):
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            return json.dumps(payload)
        return hive.collect_model_pool({"model_pool_script": script, "run": run}), calls

    def test_payload_passes_with_known_top_level_keys_only(self):
        good = self.load({"version": 1})
        out, calls = self.collect({**good, "extra": "x"})
        self.assertEqual((out, calls), (good, [[sys.executable, str(SCRIPT), "--hive-json"]]))
        broken = self.load("{not json")
        self.assertEqual(self.collect(broken)[0], broken)

    def test_unavailable_paths_never_raise(self):
        for payload in (["not", "a", "dict"], {"status": "weird"}, {}, {"status": "ok"}):
            self.assertEqual(self.collect(payload)[0], GONE)
        for script in (None, "", REPO / "scripts" / "no_such_model_pool.py"):
            self.assertEqual(self.collect(self.load({"version": 1}), script), (GONE, []), script)
        self.assertEqual(hive.collect_model_pool({}), GONE)

    def test_registered_live_and_demo(self):
        self.assertEqual(hive.default_ctx(env={})["model_pool_script"], SCRIPT)
        for demo, fn in ((False, hive.collect_model_pool), (True, hive._demo_model_pool)):
            cache = hive.live_cache(demo=demo)
            self.addCleanup(cache.close)
            src = cache.sources["model_pool"]
            self.assertEqual((src.fn, src.ttl, src.pool), (fn, hive.SLOW_TTL, "fast"))

    def test_card_reaches_the_payload_and_is_unavailable_without_the_source(self):
        self.load({"version": 1})
        ctx = {"model_pool_script": SCRIPT, "run": lambda argv, timeout: json.dumps(self.load())}
        cache = hive.HiveCache({"model_pool": {"fn": hive.collect_model_pool, "ttl": 60,
                                               "pool": "fast"}}, ctx=ctx)
        bare = hive.HiveCache({})
        self.addCleanup(cache.close)
        self.addCleanup(bare.close)
        data = cache.get()
        self.assertEqual((data["sources"]["model_pool"]["status"], data["model_pool"]),
                         ("ok", self.load()))
        self.assertEqual(bare.get()["model_pool"], GONE)

    def test_real_script_through_the_seam_and_demo_ignores_the_local_file(self):
        self.load("{not json")
        with mock.patch.dict(os.environ, self.env):
            live = hive.collect_model_pool({"model_pool_script": SCRIPT,
                                            "run": hive.default_run})
            demo = hive._demo_model_pool({})
        self.assertEqual(live, error("配置 JSON 语法错误"))
        self.assertEqual((demo["status"], demo["configured"], demo["source"], ids(demo)),
                         ("ok", False, "demo", (ACTIVE, ["devin"])))

    def test_hive_runs_with_the_module_deleted(self):
        """Uninstall: a copy of the hive without scripts/model_pool.py still imports
        and serves its payload, with the card source unavailable."""
        for name in ("hive.py", "swarm.py"):
            shutil.copy(REPO / name, self.dir / name)
        shutil.copytree(REPO / "scripts", self.dir / "scripts", ignore=shutil.ignore_patterns(
            "model_pool.py", "__pycache__"))
        code = ("import hive, json\nfor demo in (True, False):\n"
                "    c = hive.live_cache(demo=demo); c.sources = {'model_pool': "
                "c.sources['model_pool']}\n    d = c.get(); c.close()\n"
                "    print(json.dumps([d['model_pool'], d['sources']['model_pool']['status']]))")
        proc = subprocess.run([sys.executable, "-c", code], cwd=self.dir, timeout=30,
                              capture_output=True, text=True)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""))
        self.assertEqual(proc.stdout.splitlines(),
                         ['[{"status": "unavailable"}, "unavailable"]'] * 2)
        self.assertNotRegex((REPO / "hive.py").read_text(encoding="utf-8"),
                            r"import model_pool|from scripts")


POOL_UI_CHECKS = r"""
const htmls = [], mk = document.createElement;
document.createElement = t => {          // record every innerHTML the card sets
  const e = mk(t);
  Object.defineProperty(e, 'innerHTML', { get() { return ''; },
    set(v) { htmls.push(String(v)); e.children = [mk('svg')]; } });
  return e;
};
const card = () => document.getElementById('model-pool');
const body = () => document.getElementById('model-pool-body');
const walk = (n, f) => {
  if (n && typeof n === 'object') { f(n); (n.children || []).forEach(c => walk(c, f)); }
};
const find = test => { const out = []; walk(body(), n => { if (test(n)) out.push(n); }); return out; };
const cls = name => find(n => String(n.className || '').split(' ').includes(name));
const pool = (id, extra) => ({ id, label: id.toUpperCase(), vendor: id, client: id, family: id,
  model: 'm-' + id, roles: ['worker', 'guard'], enabled: true,
  url: 'https://' + id.replace('_', '-') + '.invalid/usage', ...extra });
const quota = { status: 'ok', vendors: [
  { vendor: 'claude', windows: [{ name: 'Session 5h', pct: 55 }, { name: 'Weekly 7d', pct: 88 },
                                { name: 'Fable only 7d', pct: 3 }] },
  { vendor: 'codex', windows: [{ name: 'Session 5h', pct: 5 }, { name: 'Weekly 7d', pct: 97 }] },
  { vendor: 'antigravity', windows: [
    { name: 'Gemini weekly 7d', pct: 71.94 }, { name: 'Claude/GPT weekly 7d', pct: 70.49 },
    { name: 'Gemini 5-hour 5h', pct: 74.88 }, { name: 'Claude/GPT 5-hour 5h', pct: null }] },
  { vendor: 'devin', status: 'unavailable', note: '未知', windows: [] }] };
const evil = pool('evil', { label: '<img src=x onerror=alert(1)>', vendor: 'constructor',
  family: '__proto__', roles: ['toString', 'judge'], url: 'javascript:alert(1)' });
const d = { needs_you: [], bees: [], quota, model_pool: {
  status: 'ok', configured: false, source: 'builtin', floors: { r5h: 5, r7d: 5 },
  active: [pool('claude'), pool('codex'), pool('agy_gemini', { vendor: 'antigravity', family: 'gemini' }),
           pool('agy_claude', { vendor: 'antigravity', family: 'claude' }), evil,
           pool('plain', { url: 'http://plain.invalid' }), 'junk'],
  unused: [pool('devin', { enabled: false })] } };
const badUrls = ['https://under_score.invalid', 'https://user@evil.invalid/x', 'https://u:p@evil.invalid', 'https://a.invalid/x y',
  'https://a.invalid/\u0001', 'https://a.invalid/\n', 'https://a.invalid/\u007f', 'https://a.invalid/\u00a0',
  ' https://a.invalid', 'https://a.invalid/"x', 'https://a.invalid/<x', 'HTTPS://a.invalid', 'https://',
  'https:/a.invalid', '//a.invalid', 'https://a.invalid/' + 'x'.repeat(300), 7, null, ['https://a.invalid']];
const d0 = { needs_you: [], bees: [], quota, model_pool: { status: 'ok', source: 'config', floors: { r5h: 5, r7d: 5 },
  active: badUrls.map((url, n) => pool('bad' + n, { url })), unused: [] } };
api.renderHive(d0);
assert.strictEqual(cls('mp-chip').length, badUrls.length);
assert.deepStrictEqual(find(n => n.tag === 'a' || n.href !== undefined), [], 'no refused address becomes a link');
api.renderHive({ ...d0, model_pool: { ...d0.model_pool, active: [pool('ok', { url: 'https://ok.invalid:8443/a?b=1#c' })] } });
assert.deepStrictEqual(find(n => n.tag === 'a').map(a => a.href), ['https://ok.invalid:8443/a?b=1#c']);
// Default English rendering checks
assert.strictEqual(api.getLang(), 'en');
api.renderHive(d);
assert.strictEqual(card().hidden, false);
assert.match(body().textContent, /Active · 6/);
assert.match(body().textContent, /Unused · 1/);
assert.match(body().textContent, /Source built-in default · Cooldown 5h ≤5% · 7d ≤5%/);
assert.deepStrictEqual(cls('mp-st').map(n => n.textContent),
  ['Ready 55%', 'Cool 5%', 'Ready 72%', '7d only 70%', 'Unknown', 'Unknown', 'Disabled']);
assert.deepStrictEqual(cls('mp-meta').map(n => n.textContent).slice(0, 5),
  ['m-claude · worker/guard', 'm-codex · worker/guard', 'm-agy_gemini · worker/guard',
   'm-agy_claude · worker/guard', 'm-evil · toString/judge']);
api.renderHive({ ...d, model_pool: { status: 'error', source: 'config',
  reason: 'pools[0].enabled 须为布尔值', active: [], unused: [] } });
assert.match(body().textContent, /Failed to read model pool config · pools\[0\]\.enabled must be a boolean.*Source config file$/);
// Switch to Chinese and verify full zh rendering + security invariants
api.setLang('zh');
api.renderHive(d);
assert.strictEqual(card().hidden, false);
assert.match(body().textContent, /使用中 · Active · 6/);
assert.match(body().textContent, /未使用 · Unused · 1/);
assert.match(body().textContent, /来源 内置默认 · 冷却线 5h ≤5% · 7d ≤5%/);
assert.deepStrictEqual(cls('mp-st').map(n => n.textContent),
  ['可用 55%', '冷却 5%', '可用 72%', '仅7d 70%', '未知', '未知', '未启用']);
// Sibling pools under one vendor never share a reading: with only a Gemini 5h window,
// agy_claude is unknown (not 75%), and the other way round; an unlisted agy pool too.
const agy = wins => ({ ...d, quota: { status: 'ok', vendors: [{ vendor: 'antigravity', windows: wins }] },
  model_pool: { ...d.model_pool, unused: [], active: [
    pool('agy_gemini', { vendor: 'antigravity', family: 'gemini' }),
    pool('agy_claude', { vendor: 'antigravity', family: 'claude' }),
    pool('agy_other', { vendor: 'antigravity', family: 'gemini' })] } });
const states = wins => { api.renderHive(agy(wins)); return cls('mp-st').map(n => n.textContent); };
assert.deepStrictEqual(states([{ name: 'Gemini 5-hour 5h', pct: 75 }]), ['仅5h 75%', '未知', '未知']);
assert.deepStrictEqual(cls('mp-st').map(n => n.title)[1], '5h 无读数 · 7d 无读数');
assert.ok(!/75/.test(cls('mp-chip')[1].textContent + cls('mp-st')[1].title), 'agy_claude borrows nothing');
assert.deepStrictEqual(states([{ name: 'Claude/GPT weekly 7d', pct: 40 }]), ['未知', '仅7d 40%', '未知']);
assert.deepStrictEqual(states([{ name: 'GPT 5-hour 5h', pct: 3 }, { name: 'Gemini weekly 7d', pct: 60 }]),
  ['仅7d 60%', '冷却 3%', '未知']);
assert.deepStrictEqual(states([{ name: 'Weekly 7d', pct: 90 }, { name: 'Session 5h', pct: 90 }]),
  ['未知', '未知', '未知']);
htmls.length = 0;
api.renderHive(d);
assert.deepStrictEqual(cls('mp-meta').map(n => n.textContent).slice(0, 5),
  ['m-claude · 工/守', 'm-codex · 工/守', 'm-agy_gemini · 工/守', 'm-agy_claude · 工/守',
   'm-evil · toString/judge']);
assert.strictEqual(find(n => n.className === 'mp-chip off').length, 1, 'the unused pool is greyed');
const links = find(n => n.tag === 'a');
assert.deepStrictEqual(links.map(a => a.href), ['claude', 'codex', 'agy-gemini', 'agy-claude', 'devin']
  .map(id => 'https://' + id + '.invalid/usage'), 'only https:// urls become links');
for (const a of links)
  assert.deepStrictEqual([a.target, a.rel, a.title], ['_blank', 'noopener noreferrer', '打开官方额度/充值页']);
assert.match(body().textContent, /<img src=x onerror=alert\(1\)>/, 'a label is shown as text');
assert.strictEqual(htmls.length, 7);
for (const h of htmls) assert.match(h, /^<svg viewBox="0 0 16 16"[^<]*><path [^<]*d="[MHVZhvz0-9 -]+"\/><\/svg>$/);
for (const gone of [undefined, null, { status: 'unavailable' }, { status: 'collecting' }, 'junk']) {
  api.renderHive({ ...d, model_pool: gone });
  assert.strictEqual(card().hidden, true, JSON.stringify(gone));
}
api.renderHive({ ...d, model_pool: { status: 'error', source: 'config',
  reason: 'pools[0].enabled 须为布尔值', active: [], unused: [] } });
assert.strictEqual(card().hidden, false);
assert.match(body().textContent, /模型池配置读不了 · pools\[0\]\.enabled 须为布尔值.*来源 配置文件$/);
assert.strictEqual(cls('mp-chip').length, 0);
for (const source of ['~/.config/swarm-hive/model-pool.json', '/srv/x/model-pool.json', 'toString', 7, null]) {
  api.renderHive({ ...d, model_pool: { ...d.model_pool, source } });
  assert.match(body().textContent, /来源 \? · /, 'a source outside the three fixed words is never shown');
  assert.ok(!/swarm-hive|srv|native code/.test(body().textContent));
}
api.renderHive({ ...d, model_pool: { status: 'ok', active: 5, unused: 'x', floors: null } });
assert.match(body().textContent, /Active · 0.*Unused · 0/, 'odd lists never break the page');
console.log('model pool checks passed');
"""


class PoolUiTest(unittest.TestCase):
    def test_card_is_hidden_until_the_payload_says_otherwise(self):
        page = (REPO / "index.html").read_text(encoding="utf-8")
        self.assertIn('<div class="tcard mp-card" id="model-pool" hidden>', page)
        card = page[page.index("const MP_ICON"):page.index("const chamberEls")]
        self.assertEqual(re.findall(r"innerHTML\s*=\s*(\S+)", card), ["'<svg"])
        self.assertIn("const link = mpHref(p.url);", card)
        self.assertEqual(re.findall(r"(.*)\.href\s*=", card), ["  if (link) { open"])
        self.assertNotRegex(card, r"includes\(p\.family\)|if \(fam\.length\)")

    @unittest.skipUnless(shutil.which("node"), "node needed for the DOM-stub harness")
    def test_card_groups_states_links_and_safe_rendering(self):
        stubs, marker, _ = test_hive.HIVE_UI_HARNESS.partition("const calm")
        self.assertTrue(marker, "the DOM stubs in test_hive.py moved")
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(stubs + POOL_UI_CHECKS, encoding="utf-8")
            out = subprocess.run(["node", str(harness), str(REPO / "index.html")],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("model pool checks passed", out.stdout)


if __name__ == "__main__":
    unittest.main()
