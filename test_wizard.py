"""Tests for wizard.py: run with `python3 -m unittest test_wizard.py`. Nothing here touches ~."""
import json, os, re, shutil, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import wizard
from unittest.mock import patch

REPO = Path(wizard.__file__).resolve().parent
sys.path.insert(0, str(REPO / "tools"))
import make_demo                                  # the shared demo-snapshot gate
LITE = REPO / "steps.toml"
SKILL_NAMES = ("swarm-hive", "queen", "secretary", "planner", "handoff",
               "devin-swarm", "swarm-config", "swarm-quota")

TINY = """steps = [
  {id = "ready", group = "A", title = "Always ready", check = "echo all good", manual = "echo nothing"},
  {id = "fix", group = "B", title = "Fixable", check = "echo missing >&2; exit 1", run = "echo out; echo err >&2; exit 3"},
  {id = "slow", group = "B", title = "Slow", check = "exit 1", run = "sleep 0.5; echo done", timeout = 5},
]
"""
EXTRA = TINY.replace('exit 3"}', 'exit 3", extra = 1}')
FULL = """steps = [
  {id = "manual-only", group = "G", title = "Manual step", check = "exit 1", manual = "echo do it yourself"},
  {id = "auto-run", group = "G", title = "Runnable", check = "exit 1", run = "echo ran", timeout = 5},
]
"""

# Tools the Swarm Lite steps (and install-launcher.sh) use; symlinked into the stub PATH.
UTILS = ("sh", "cat", "chmod", "cmp", "cp", "dirname", "grep", "head", "mkdir",
         "mktemp", "mv", "rm", "sed", "sleep")


def make_bin(root, stubs=None, real=()):
    """A clean PATH directory: symlinks to real coreutils plus stub commands. No real CLIs,
    no real git, so 'command -v' answers only what a fixture declared. `real` additionally
    links tools that must behave truly (e.g. python3 running wizard.py --help)."""
    d = Path(root) / "bin"
    d.mkdir(parents=True, exist_ok=True)
    for tool in UTILS + tuple(real):
        target = d / tool
        if not target.exists() and (found := shutil.which(tool)):
            target.symlink_to(found)
    for name, body in (stubs or {}).items():
        p = d / name
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)
    return d


def lite_env(home, bin_dir, **extra):
    """An isolated machine: empty HOME, stub-only PATH, XDG dirs inside HOME, all
    MUSEHIVE_* overrides cleared unless the caller passes one."""
    env = {"HOME": str(home), "PATH": str(bin_dir),
           "XDG_STATE_HOME": str(home / "state"), "XDG_CONFIG_HOME": str(home / ".config"),
           "MUSEHIVE_FULL_STEPS": "", "MUSEHIVE_SKILLS_DIR": "", "MUSEHIVE_BIN_DIR": ""}
    env.update({k: str(v) for k, v in extra.items()})
    return patch.dict("os.environ", env)


def get_json(url, token, path):
    req = urllib.request.Request(url + path, headers={"X-Wizard-Token": token})
    return json.loads(urllib.request.urlopen(req).read())


def post(url, token, path):
    req = urllib.request.Request(url + path, method="POST", headers={"X-Wizard-Token": token})
    return urllib.request.urlopen(req).read().decode()


class SchemaTest(unittest.TestCase):
    def test_real_steps_toml(self):
        steps = wizard.load_steps(LITE)
        self.assertEqual(list(dict.fromkeys(s["group"] for s in steps)), ["1. Prerequisites",
                         "2. Agent CLI", "3. Swarm skills", "4. This console"])
        for s in steps:
            self.assertLessEqual(set(s), wizard.KEYS)
            self.assertNotEqual("run" in s, "manual" in s, s["id"])

    def test_rejects_bad_steps(self):
        for bad in ('[[steps]]\nid="x"\ngroup="g"\ntitle="t"\ncheck="true"',
                    EXTRA, TINY.replace('"fix"', '"ready"'), 'steps = []'):
            with tempfile.NamedTemporaryFile("w", suffix=".toml") as f, self.subTest(bad=bad[-20:]):
                f.write(bad), f.flush()
                self.assertRaises(ValueError, wizard.load_steps, f.name)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        cls.tmp.write(TINY), cls.tmp.close()
        cls.srv = wizard.serve(cls.tmp.name, port=0)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        cls.tok = cls.srv.token
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(), cls.srv.server_close(), Path(cls.tmp.name).unlink(missing_ok=True)

    def req(self, path, method="GET", token=True):
        hdrs = {"X-Wizard-Token": self.tok} if token is True else ({"X-Wizard-Token": token} if token else {})
        return urllib.request.urlopen(urllib.request.Request(self.url + path, method=method, headers=hdrs))

    def test_index_and_token_guard(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(self.url + "/")
        self.assertEqual(e.exception.code, 403)
        with urllib.request.urlopen(f"{self.url}/?token={self.tok}") as r:
            body = r.read().decode()
        self.assertIn(self.tok, body)
        self.assertIn("/api/status", body)

    def test_status(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.req("/api/status", token=False)
        self.assertEqual(e.exception.code, 403)
        with self.req("/api/status") as r:
            data = json.loads(r.read())
        rows = {x["id"]: x for x in data["steps"]}
        self.assertTrue(rows["ready"]["ok"])
        self.assertFalse(rows["fix"]["ok"])
        self.assertFalse(data["ready"])
        self.assertEqual(data["profile"]["name"], "custom")

    def test_roster_has_same_token_guard(self):
        for token in (False, "bad"):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.req("/api/roster", token=token)
            self.assertEqual(error.exception.code, 403)
        with self.req("/api/roster") as response:
            self.assertIn(json.loads(response.read())["mode"], ("empty", "snapshot", "error"))
        with patch.object(self.srv, "demo_roster", True, create=True):
            with self.req("/api/roster") as response:
                self.assertEqual(json.loads(response.read())["mode"], "demo")

    def test_run_streams_and_rejects(self):
        with self.req("/api/run/fix", "POST") as r:
            body = r.read().decode()
        self.assertIn('data: "out"', body)
        self.assertIn("event: exit\ndata: 3", body)
        for path, tok, code in (("/api/run/ready", True, 400), ("/api/run/nope", True, 404), ("/api/run/fix", "bad", 403)):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.req(path, "POST", token=tok)
            self.assertEqual(e.exception.code, code)

    def test_global_run_serialization(self):
        t = threading.Thread(target=lambda: self.req("/api/run/slow", "POST").read())
        t.start()
        time.sleep(0.1)
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.req("/api/run/fix", "POST")
            self.assertEqual(e.exception.code, 409)
        finally:
            t.join()


class ReuseTest(unittest.TestCase):
    """A second launch reuses the wizard that is already running instead of starting another one."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = patch.dict("os.environ", {"XDG_STATE_HOME": self.dir.name})
        self.env.start()
        self.steps = Path(self.dir.name) / "steps.toml"
        self.steps.write_text(TINY)
        self.srv = wizard.serve(self.steps, port=0)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.mode = {"api_version": wizard.API_VERSION, "profile": "custom",
                     "steps": str(self.steps.resolve()), "roster": None, "demo": False}

    def tearDown(self):
        self.srv.shutdown(), self.srv.server_close()
        self.env.stop(), self.dir.cleanup()

    def test_record_is_private_and_found(self):
        url = wizard.record(self.srv, self.mode)
        path = wizard.state_path()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(wizard.running()["url"], url)
        wizard.forget()
        self.assertFalse(path.exists())

    def test_stale_or_foreign_record(self):
        path = wizard.state_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"pid": 2**22 + 12345, "url": "http://127.0.0.1:1/?token=x", "mode": {}}))
        self.assertIsNone(wizard.running())
        wizard.forget()                       # not this process's record: kept
        self.assertTrue(path.exists())
        url = wizard.record(self.srv, self.mode)
        path.write_text(json.dumps({"pid": wizard.os.getpid(), "url": url.replace(self.srv.token, "bad"), "mode": {}}))
        self.assertIsNone(wizard.running())   # wrong token: no answer counts as not running

    def test_second_launch_reuses(self):
        url = wizard.record(self.srv, self.mode)
        with patch("builtins.print") as out, patch.object(wizard, "serve") as serve:
            wizard.main(["--no-open", "--steps", str(self.steps)])
        serve.assert_not_called()
        self.assertIn(url, out.call_args[0][0])
        self.assertIn("already running", out.call_args[0][0])

    def test_other_options_refused(self):
        wizard.record(self.srv, self.mode)
        with patch.object(wizard, "serve") as serve, self.assertRaises(SystemExit) as e:
            wizard.main(["--no-open", "--demo", "--steps", str(self.steps)])
        serve.assert_not_called()
        self.assertIn("--new", str(e.exception.code))

    def test_other_profile_refused(self):
        """The reuse check compares the resolved steps path, so auto->lite vs --steps differ."""
        wizard.record(self.srv, self.mode)
        with patch.object(wizard, "serve") as serve, self.assertRaises(SystemExit):
            wizard.main(["--no-open", "--profile", "lite"])
        serve.assert_not_called()

    def test_same_steps_other_profile_label_refused(self):
        """The same steps file under a different resolved profile is not silently reused."""
        wizard.record(self.srv, dict(self.mode, profile="lite"))
        with patch.object(wizard, "serve") as serve, self.assertRaises(SystemExit) as e:
            wizard.main(["--no-open", "--steps", str(self.steps)])
        serve.assert_not_called()
        self.assertIn("--new", str(e.exception.code))

    def test_legacy_record_without_api_version_refused(self):
        """A server.json written by an older musehive has no api_version: restart, don't reuse."""
        legacy_mode = {"steps": str(self.steps.resolve()), "roster": None, "demo": False}
        wizard.record(self.srv, legacy_mode)
        with patch.object(wizard, "serve") as serve, self.assertRaises(SystemExit) as e:
            wizard.main(["--no-open", "--steps", str(self.steps)])
        serve.assert_not_called()
        self.assertIn("--new", str(e.exception.code))


class ProfileResolutionTest(unittest.TestCase):
    """--steps wins; auto is Full MuseOS only when an external full-profile file exists."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = lite_env(self.home, Path("/nonexistent-bin"))
        env.start()
        self.addCleanup(env.stop)

    def full_file(self, name="museos"):
        path = self.home / ".config" / name / ("musehive-steps.toml" if name == "museos" else "profile.toml")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(TINY)
        return path

    def test_lite_and_auto_default_to_bundled(self):
        self.assertEqual(wizard.resolve_steps(None, "lite"), (LITE, "lite"))
        self.assertEqual(wizard.resolve_steps(None, "auto"), (LITE, "lite"))

    def test_auto_and_full_find_external_file(self):
        full = self.full_file()
        self.assertEqual(wizard.resolve_steps(None, "auto"), (full, "full"))
        self.assertEqual(wizard.resolve_steps(None, "full"), (full, "full"))
        self.assertEqual(wizard.resolve_steps(None, "lite"), (LITE, "lite"))  # lite ignores it

    def test_musehive_profile_toml_also_counts(self):
        alt = self.full_file("musehive")
        self.assertEqual(wizard.resolve_steps(None, "auto"), (alt, "full"))

    def test_full_without_file_exits(self):
        with self.assertRaises(SystemExit) as e:
            wizard.resolve_steps(None, "full")
        self.assertIn("no Full MuseOS profile", str(e.exception.code))

    def test_relative_xdg_config_home_is_ignored(self):
        """Per the XDG spec a relative XDG_CONFIG_HOME is invalid - auto falls back to ~/.config."""
        alt = Path(self.tmp.name) / "altcfg"          # only reachable through XDG_CONFIG_HOME
        (alt / "museos").mkdir(parents=True)
        full = alt / "museos/musehive-steps.toml"
        full.write_text(TINY)
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": str(alt)}):
            self.assertEqual(wizard.resolve_steps(None, "auto"), (full, "full"))
        rel = os.path.relpath(alt)
        self.assertFalse(os.path.isabs(rel))
        with patch.dict("os.environ", {"XDG_CONFIG_HOME": rel}):
            self.assertEqual(wizard.resolve_steps(None, "auto"), (LITE, "lite"))

    def test_env_override_points_elsewhere(self):
        elsewhere = self.home / "elsewhere.toml"
        elsewhere.write_text(TINY)
        with patch.dict("os.environ", {"MUSEHIVE_FULL_STEPS": str(elsewhere)}):
            self.assertEqual(wizard.resolve_steps(None, "auto"), (elsewhere, "full"))

    def test_steps_argument_always_wins(self):
        mine = self.home / "mine.toml"
        self.assertEqual(wizard.resolve_steps(str(mine), "full"), (mine, "custom"))
        self.assertEqual(wizard.resolve_steps(str(mine), "lite"), (mine, "custom"))


class LiteFlowTest(unittest.TestCase):
    """The bundled Swarm Lite checklist against isolated HOME/PATH fixtures."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()

    def serve_lite(self, stubs=None, real=(), skills_dir="", bin_target=""):
        bin_dir = make_bin(Path(self.tmp.name), stubs, real)
        env = lite_env(self.home, bin_dir, MUSEHIVE_SKILLS_DIR=skills_dir,
                       MUSEHIVE_BIN_DIR=bin_target)
        env.start()
        self.addCleanup(env.stop)
        srv = wizard.serve(LITE, port=0, profile="lite")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    def pack_fixture(self):
        src = Path(self.tmp.name) / "pack"
        for name in SKILL_NAMES:
            (src / name).mkdir(parents=True)
            (src / name / "SKILL.md").write_text(f"# {name}\n")
        return src

    def status(self, srv, url):
        return get_json(url, srv.token, "/api/status")

    def test_blank_home_cold_start(self):
        srv, url = self.serve_lite()                      # empty HOME, no tool stubs
        data = self.status(srv, url)
        self.assertEqual(data["profile"]["name"], "lite")
        self.assertFalse(data["ready"])
        rows = {s["id"]: s for s in data["steps"]}
        self.assertEqual(set(rows), {"python", "git", "agent-cli", "swarm-skills", "musehive-launcher"})
        self.assertFalse(any(s["ok"] for s in rows.values()), "a blank box must start fully unchecked")
        out = post(url, srv.token, "/api/run/swarm-skills")          # no pack source: guided, exits 1
        self.assertIn("MUSEHIVE_SKILLS_DIR", out)
        self.assertIn("event: exit\ndata: 1", out)

    def test_half_installed_resume_and_idempotent_launcher(self):
        srv, url = self.serve_lite(real=("python3",),
                                   stubs={"git": "echo 'git version 2.43.0'",
                                          "claude": "echo 'claude 1.0.0-stub'"})
        rows = {s["id"]: s for s in self.status(srv, url)["steps"]}
        self.assertEqual({i for i, s in rows.items() if s["ok"]}, {"python", "git", "agent-cli"})
        self.assertEqual({i for i, s in rows.items() if not s["ok"]},
                         {"swarm-skills", "musehive-launcher"})

        # Install the launcher; byte-identical second run writes nothing again.
        self.assertIn("event: exit\ndata: 0", post(url, srv.token, "/api/run/musehive-launcher"))
        launcher = self.home / ".local/bin/musehive"
        self.assertTrue(os.access(launcher, os.X_OK))
        content, mtime = launcher.read_bytes(), launcher.stat().st_mtime_ns
        self.assertIn(str(LITE.parent / "wizard.py"), content.decode())
        out = post(url, srv.token, "/api/run/musehive-launcher")
        self.assertIn("already up to date", out)
        self.assertEqual(launcher.read_bytes(), content)             # zero duplicate writes
        self.assertEqual(launcher.stat().st_mtime_ns, mtime)

        # `musehive` itself runs this checkout's wizard.py (argparse works under the stub PATH).
        help_out = subprocess.run([str(launcher), "--help"], capture_output=True, text=True, timeout=30)
        self.assertEqual(help_out.returncode, 0)
        self.assertIn("--profile", help_out.stdout)

        # Reopen (a fresh server over the same HOME): resumes where setup stopped —
        # launcher green, skills still pending.
        srv2 = wizard.serve(LITE, port=0, profile="lite")
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv2.shutdown(), srv2.server_close()))
        url2 = f"http://127.0.0.1:{srv2.server_address[1]}"
        rows = {s["id"]: s for s in self.status(srv2, url2)["steps"]}
        self.assertTrue(rows["musehive-launcher"]["ok"])
        self.assertFalse(rows["swarm-skills"]["ok"])

    def test_skills_run_installs_pack_and_reaches_ready(self):
        src = self.pack_fixture()
        (self.home / ".claude/skills").mkdir(parents=True)     # one client folder exists
        srv, url = self.serve_lite(real=("python3",), skills_dir=src,
                                   stubs={"git": "echo 'git version 2.43.0'",
                                          "claude": "echo 'claude 1.0.0-stub'"})
        out = post(url, srv.token, "/api/run/swarm-skills")
        self.assertIn("event: exit\ndata: 0", out)
        for name in SKILL_NAMES:
            self.assertTrue((self.home / ".claude/skills" / name / "SKILL.md").exists(), name)
        self.assertFalse((self.home / ".codex").exists(), "absent client folders stay absent")

        # Re-run is idempotent, then finishing the launcher makes the whole board green.
        self.assertIn("event: exit\ndata: 0", post(url, srv.token, "/api/run/swarm-skills"))
        self.assertIn("event: exit\ndata: 0", post(url, srv.token, "/api/run/musehive-launcher"))
        data = self.status(srv, url)
        self.assertTrue(data["ready"])
        self.assertTrue(all(s["ok"] for s in data["steps"]))
        self.assertEqual(data["profile"]["label"], "Swarm Lite")
        self.assertEqual(data["profile"]["owner"], "install.sh --pack swarm")

        # The served page carries the ready-state contract: profile badge + auto-land on swarm.
        body = urllib.request.urlopen(f"{url}/?token={srv.token}").read().decode()
        self.assertIn(srv.token, body)
        self.assertIn("profile-badge", body)
        self.assertIn("if (d.ready) view('swarm')", body)

    def test_missing_pack_member_fails_run(self):
        src = self.pack_fixture()
        (src / "queen").rename(src / "queen-moved")            # 7/8 present in the source
        (self.home / ".claude/skills").mkdir(parents=True)
        srv, url = self.serve_lite(real=("python3",), skills_dir=src)
        out = post(url, srv.token, "/api/run/swarm-skills")
        self.assertIn("queen", out)
        self.assertIn("SKILL.md", out)
        self.assertIn("event: exit\ndata: 1", out)

    def test_empty_skill_dir_is_not_a_skill(self):
        """Directories alone never count: a skill needs a readable, non-empty SKILL.md."""
        dest = self.home / ".claude/skills"
        for name in SKILL_NAMES:
            (dest / name).mkdir(parents=True)
            if name != "queen":
                (dest / name / "SKILL.md").write_text(f"# {name}\n")
        srv, url = self.serve_lite(real=("python3",))
        rows = {s["id"]: s for s in self.status(srv, url)["steps"]}
        self.assertFalse(rows["swarm-skills"]["ok"])
        self.assertIn("7/8", rows["swarm-skills"]["detail"])

        # The same rule guards the source pack: a SKILL.md that vanished fails the run.
        src = self.pack_fixture()
        (src / "queen" / "SKILL.md").unlink()
        with patch.dict("os.environ", {"MUSEHIVE_SKILLS_DIR": str(src)}):
            out = post(url, srv.token, "/api/run/swarm-skills")
        self.assertIn("queen", out)
        self.assertIn("event: exit\ndata: 1", out)

    def test_launcher_escapes_weird_checkout_path(self):
        """Spaces, $, ' and \" in a checkout path are embedded safely single-quoted."""
        weird = Path(self.tmp.name) / "weird $dir's \"x\""
        weird.mkdir()
        for f in ("wizard.py", "swarm.py", "hive.py"):
            shutil.copy(REPO / f, weird / f)
        bin_dir = Path(self.tmp.name) / "bin-out"
        tools = make_bin(Path(self.tmp.name) / "tools2", real=("python3",))
        env = {"HOME": str(self.home), "PATH": str(tools),
               "MUSEHIVE_HOME": str(weird), "MUSEHIVE_BIN_DIR": str(bin_dir)}
        out = subprocess.run(["sh", str(REPO / "scripts/install-launcher.sh")],
                             env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        launcher = bin_dir / "musehive"
        body = launcher.read_text()
        self.assertIn("exec python3 '", body)
        self.assertNotIn(f'"{weird}', body)
        help_out = subprocess.run([str(launcher), "--help"],
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(help_out.returncode, 0, help_out.stderr)
        self.assertIn("--profile", help_out.stdout)

    def test_launcher_install_rejects_directory_target(self):
        bin_dir = self.home / ".local/bin"
        (bin_dir / "musehive").mkdir(parents=True)          # a directory already sits on the target
        tools = make_bin(Path(self.tmp.name) / "tools3")
        out = subprocess.run(["sh", str(REPO / "scripts/install-launcher.sh")],
                             env={"HOME": str(self.home), "PATH": str(tools),
                                  "MUSEHIVE_HOME": str(REPO)},
                             capture_output=True, text=True, timeout=30)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("directory", out.stderr)
        self.assertTrue((bin_dir / "musehive").is_dir(), "target dir must stay untouched")

    def test_launcher_check_honours_bin_dir_and_repairs_exec_bit(self):
        bin_target = Path(self.tmp.name) / "custom-bin"
        bin_target.mkdir()
        foreign = bin_target / "musehive"
        foreign.write_text("#!/bin/sh\nexec python3 '/other/checkout/wizard.py' \"$@\"\n")
        foreign.chmod(0o755)
        srv, url = self.serve_lite(real=("python3",), bin_target=str(bin_target))

        # An executable mentioning wizard.py but pointing elsewhere does not count.
        rows = {s["id"]: s for s in self.status(srv, url)["steps"]}
        self.assertFalse(rows["musehive-launcher"]["ok"])
        self.assertIn("event: exit\ndata: 0", post(url, srv.token, "/api/run/musehive-launcher"))
        launcher = bin_target / "musehive"
        self.assertTrue(os.access(launcher, os.X_OK))
        rows = {s["id"]: s for s in self.status(srv, url)["steps"]}
        self.assertTrue(rows["musehive-launcher"]["ok"], rows["musehive-launcher"]["detail"])

        # A stripped +x fails the check and is repaired in place, not "up to date".
        launcher.chmod(0o644)
        rows = {s["id"]: s for s in self.status(srv, url)["steps"]}
        self.assertFalse(rows["musehive-launcher"]["ok"])
        out = post(url, srv.token, "/api/run/musehive-launcher")
        self.assertIn("restored exec permission", out)
        self.assertTrue(os.access(launcher, os.X_OK))

    def test_pack_source_is_client_dir_itself_not_destroyed(self):
        """MUSEHIVE_SKILLS_DIR pointing at the client's own skills dir must not delete it."""
        skills = self.home / ".claude/skills"
        for name in SKILL_NAMES:
            (skills / name).mkdir(parents=True)
            (skills / name / "SKILL.md").write_text(f"# {name}\n")
            (skills / name / "keep.txt").write_text("mine")
        srv, url = self.serve_lite(real=("python3",), skills_dir=skills)
        out = post(url, srv.token, "/api/run/swarm-skills")
        self.assertIn("source pack", out)
        self.assertIn("event: exit\ndata: 0", out)
        for name in SKILL_NAMES:
            self.assertEqual((skills / name / "keep.txt").read_text(), "mine", name)

    def test_pack_inside_client_dir_installs_beside_it(self):
        """A pack checked out inside a skills folder installs next to itself safely."""
        skills = self.home / ".claude/skills"
        src = skills / "pack"
        for name in SKILL_NAMES:
            (src / name).mkdir(parents=True)
            (src / name / "SKILL.md").write_text(f"# {name}\n")
        srv, url = self.serve_lite(real=("python3",), skills_dir=src)
        out = post(url, srv.token, "/api/run/swarm-skills")
        self.assertIn("event: exit\ndata: 0", out)
        for name in SKILL_NAMES:
            self.assertEqual((skills / name / "SKILL.md").read_text(), f"# {name}\n", name)
            self.assertTrue((src / name / "SKILL.md").exists(), "source pack must stay")


class ExternalProfileTest(unittest.TestCase):
    """An external Full MuseOS checklist serves, badges, and still guards manual steps."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name)
        env = lite_env(self.home, make_bin(Path(self.tmp.name)))
        env.start()
        self.addCleanup(env.stop)
        self.srv = None

    def tearDown(self):
        if self.srv:
            self.srv.shutdown(), self.srv.server_close()

    def serve(self, steps_path, profile):
        self.srv = wizard.serve(steps_path, port=0, profile=profile)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.srv.server_address[1]}", self.srv.token

    def test_config_museos_profile_serves_full(self):
        full = self.home / ".config/museos/musehive-steps.toml"
        full.parent.mkdir(parents=True)
        full.write_text(FULL)
        steps_path, name = wizard.resolve_steps(None, "auto")
        self.assertEqual(name, "full")
        url, tok = self.serve(steps_path, name)
        data = get_json(url, tok, "/api/status")
        self.assertEqual(data["profile"]["name"], "full")
        self.assertEqual(data["profile"]["label"], "Full MuseOS")
        self.assertEqual(data["profile"]["owner"], "my-rules safe-update")
        self.assertEqual({s["id"] for s in data["steps"]}, {"manual-only", "auto-run"})
        # Manual steps of an external profile still refuse POST with 400.
        with self.assertRaises(urllib.error.HTTPError) as e:
            post(url, tok, "/api/run/manual-only")
        self.assertEqual(e.exception.code, 400)
        self.assertIn("event: exit\ndata: 0", post(url, tok, "/api/run/auto-run"))

    def test_steps_override_is_a_custom_profile(self):
        custom = self.home / "mine.toml"
        custom.write_text(FULL)
        url, tok = self.serve(custom, "custom")
        data = get_json(url, tok, "/api/status")
        self.assertEqual(data["profile"]["name"], "custom")
        self.assertEqual(data["profile"]["owner"], "your own --steps file")
        with self.assertRaises(urllib.error.HTTPError) as e:
            post(url, tok, "/api/run/manual-only")
        self.assertEqual(e.exception.code, 400)


class ShutdownApiTest(unittest.TestCase):
    """POST /api/shutdown: same token+Host guards as a run, 409 while a step is in
    flight, and after answering 200 the server unwinds itself."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = patch.dict("os.environ", {"XDG_STATE_HOME": self.dir.name})
        self.env.start()
        self.steps = Path(self.dir.name) / "steps.toml"
        self.steps.write_text(TINY)
        self.srv = wizard.serve(self.steps, port=0)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(lambda: (self.srv.shutdown(), self.srv.server_close(),
                                 self.thread.join(timeout=5)))

    def stop(self, token=True, host=None):
        hdrs = {}
        if token is True:
            hdrs["X-Wizard-Token"] = self.srv.token
        elif token:
            hdrs["X-Wizard-Token"] = token
        if host:
            hdrs["Host"] = host
        req = urllib.request.Request(self.url + "/api/shutdown", method="POST", headers=hdrs)
        return urllib.request.urlopen(req, timeout=5)

    def alive(self):
        req = urllib.request.Request(self.url + "/api/status",
                                     headers={"X-Wizard-Token": self.srv.token})
        return json.loads(urllib.request.urlopen(req, timeout=5).read())

    def test_shutdown_needs_token_and_local_host(self):
        for token in (False, "bad"):
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.stop(token=token)
            self.assertEqual(e.exception.code, 403)
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.stop(host="anywhere.example")
        self.assertEqual(e.exception.code, 403)
        self.assertTrue(self.thread.is_alive())
        self.alive()                                    # still serving after every refusal

    def test_shutdown_refused_while_a_step_runs(self):
        t = threading.Thread(target=lambda: post(self.url, self.srv.token, "/api/run/slow"))
        t.start()
        deadline = time.monotonic() + 5
        while self.srv.active_run != "slow" and time.monotonic() < deadline:
            time.sleep(0.01)
        try:
            with self.assertRaises(urllib.error.HTTPError) as e:
                self.stop()
            self.assertEqual(e.exception.code, 409)
            self.assertIn("still running", e.exception.read().decode())
        finally:
            t.join(timeout=10)
        self.assertTrue(self.thread.is_alive())         # the run finished; server stays up
        self.alive()

    def test_shutdown_answers_then_the_server_exits(self):
        with self.stop() as r:
            self.assertEqual(json.loads(r.read()), {"stopped": True})
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive())
        self.srv.server_close()                 # serve_forever's exit does not free the
        with self.assertRaises(OSError):        # listen socket; `with server` does on main()
            self.alive()

    def test_repeated_shutdown_starts_shutdown_once(self):
        """A second /api/shutdown sees `stopping` under the lock: still 200, but the
        shutdown thread is never spawned twice."""
        calls = []
        with patch.object(self.srv, "shutdown", lambda: calls.append(1)):
            for _ in range(2):
                with self.stop() as r:
                    self.assertEqual(json.loads(r.read()), {"stopped": True})
            time.sleep(0.2)                     # let the daemon thread run
            self.assertEqual(calls, [1])
            self.assertTrue(self.srv.stopping)

    def test_shutdown_and_a_run_collide_exactly_one_wins(self):
        """A run and a stop racing on the same lock can never both proceed: either the
        run holds active_run and the stop gets 409, or stopping lands first and the run
        gets 409 (or its connection dies with the server)."""
        results = {}

        def do_run():
            req = urllib.request.Request(self.url + "/api/run/slow", method="POST",
                                         headers={"X-Wizard-Token": self.srv.token})
            try:
                urllib.request.urlopen(req, timeout=10).read()
                results["run"] = 200
            except urllib.error.HTTPError as e:
                results["run"] = e.code
            except OSError:
                results["run"] = "lost"         # the server died before answering

        def do_stop():
            try:
                self.stop()
                results["stop"] = 200
            except urllib.error.HTTPError as e:
                results["stop"] = e.code
            except OSError:
                results["stop"] = "lost"

        gate = threading.Barrier(2)
        ts = [threading.Thread(target=lambda f=f: (gate.wait(), f()), daemon=True)
              for f in (do_run, do_stop)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(15)
        if results.get("stop") == 200:
            self.assertIn(results["run"], (409, "lost"))
            self.assertTrue(self.srv.stopping)
        else:
            self.assertEqual((results["run"], results["stop"]), (200, 409))
            self.assertFalse(self.srv.stopping)

    def test_page_carries_the_stop_button(self):
        body = urllib.request.urlopen(f"{self.url}/?token={self.srv.token}").read().decode()
        self.assertIn('id="stop-btn"', body)
        self.assertIn('id="console-pill"', body)
        self.assertIn("/api/shutdown", body)


class StopCliTest(unittest.TestCase):
    """`musehive --stop`: idempotent when nothing runs, stale records cleaned only for
    dead pids, and a foreign live pid is never signaled."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.env = patch.dict("os.environ", {"XDG_STATE_HOME": self.dir.name})
        self.env.start()
        self.steps = Path(self.dir.name) / "steps.toml"
        self.steps.write_text(TINY)
        self.procs = []
        self.addCleanup(self.dir.cleanup)
        self.addCleanup(self.env.stop)
        self.addCleanup(self.stop_procs)

    def stop_procs(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
        for p in self.procs:
            try:
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()

    def spawn_console(self, steps=None, extra=()):
        """A real `wizard.py` subprocess on a random port; a reaper thread keeps its
        exit visible to os.kill(pid, 0) instead of lingering as a zombie."""
        env = dict(os.environ, XDG_STATE_HOME=self.dir.name, PYTHONDONTWRITEBYTECODE="1")
        p = subprocess.Popen([sys.executable, str(REPO / "wizard.py"), "--no-open",
                              "--steps", str(steps or self.steps), "--port", "0", *extra],
                             env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        threading.Thread(target=p.wait, daemon=True).start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if (rec := wizard.running()) is not None:
                return p, rec
            if p.poll() is not None:
                self.fail(f"wizard exited early: {p.stdout.read()}")
            time.sleep(0.05)
        self.fail("the spawned console never recorded itself")

    def record(self, pid, url, mode=None):
        path = wizard.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"pid": pid, "url": url, "mode": mode or {}}))
        return path

    def no_signal_spy(self):
        """Patches os.kill: liveness probes (sig 0) pass through; any real signal is
        recorded instead of delivered — --stop must never send one."""
        sent, real = [], os.kill
        def spy(pid, sig=0):
            if sig:
                sent.append((pid, sig))
                return None
            return real(pid, sig)
        return sent, patch.object(wizard.os, "kill", spy)

    def fake_console(self, post):
        """A pretend console for --stop: GET answers 200 (the token probe passes);
        POST /api/shutdown does what `post` says ("404" or "hang")."""
        import http.server

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")
            def do_POST(self):
                if post == "404":
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:                                   # "hang": never answers in time
                    time.sleep(30)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return f"http://127.0.0.1:{srv.server_address[1]}/?token=t"

    def test_stop_when_nothing_is_running(self):
        with patch("builtins.print") as out:
            self.assertIsNone(wizard.main(["--stop"]))
        self.assertIn("musehive is not running", out.call_args[0][0])

    def test_stop_removes_only_a_dead_pid_record(self):
        path = wizard.state_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"pid": 2**22 + 12345,
                                    "url": "http://127.0.0.1:1/?token=x", "mode": {}}))
        with patch("builtins.print"):
            wizard.main(["--stop"])
        self.assertFalse(path.exists(), "a dead pid's record is stale and gets removed")

    def test_stop_never_signals_a_foreign_live_pid(self):
        proc = subprocess.Popen(["sleep", "30"])
        self.procs.append(proc)
        path = self.record(proc.pid, "http://127.0.0.1:1/?token=x")
        sent, spy = self.no_signal_spy()
        with spy, self.assertRaises(SystemExit) as e:
            wizard.main(["--stop"])
        self.assertIn(str(proc.pid), str(e.exception.code),
                      "a live pid is never called 'not running' — it exits non-zero")
        self.assertIn("does not answer", str(e.exception.code))
        self.assertEqual(sent, [], "a live foreign pid must never be signaled")
        self.assertIsNone(proc.poll())
        self.assertTrue(path.exists(), "a live pid's record is kept")

    def test_stop_on_unreadable_record_exits(self):
        path = wizard.state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("not json")
        with patch("builtins.print") as out, self.assertRaises(SystemExit) as e:
            wizard.main(["--stop"])
        self.assertIn("cannot read", str(e.exception.code))
        self.assertFalse(out.called, "an unreadable record is never called 'not running'")

    def test_stop_on_foreign_url_record_exits(self):
        proc = subprocess.Popen(["sleep", "30"])
        self.procs.append(proc)
        path = self.record(proc.pid, "http://evil.example.com/x?token=y")
        sent, spy = self.no_signal_spy()
        with spy, self.assertRaises(SystemExit) as e:
            wizard.main(["--stop"])
        self.assertIn("loopback", str(e.exception.code))
        self.assertEqual(sent, [])
        self.assertIsNone(proc.poll())
        self.assertTrue(path.exists())

    def test_stop_on_404_names_an_old_musehive_without_signaling(self):
        """An older musehive has no /api/shutdown: its 404 proves the pid, yet it must
        NOT be signaled mid-install — --stop names it and exits non-zero."""
        url = self.fake_console("404")
        self.record(os.getpid(), url)               # a live pid that answers like a console
        sent, spy = self.no_signal_spy()
        with spy, self.assertRaises(SystemExit) as e:
            wizard.main(["--stop"])
        self.assertIn("too old to stop itself", str(e.exception.code))
        self.assertEqual(sent, [], "no signal on a 404")

    def test_stop_on_post_timeout_reports_unknown_without_signaling(self):
        """A POST that never comes back leaves the outcome unknown: non-zero exit and
        still no signal — the pid may still be running."""
        url = self.fake_console("hang")
        self.record(os.getpid(), url)
        sent, spy = self.no_signal_spy()
        with spy, self.assertRaises(SystemExit) as e:
            wizard.main(["--stop"])
        self.assertIn("stop result unknown", str(e.exception.code))
        self.assertEqual(sent, [], "no signal on a timeout")

    def test_stop_cannot_clobber_a_new_record(self):
        """--stop's stale-record check and unlink run under server.json.lock: a new
        console's record() waits its turn instead of being unlinked as 'stale'."""
        dead = 2**22 + 12345
        path = self.record(dead, "http://127.0.0.1:1/?token=x")
        srv = wizard.serve(self.steps, port=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))

        entered, release = threading.Event(), threading.Event()
        real_kill = os.kill
        def hooked(pid, sig=0):
            if sig == 0 and pid == dead:            # --stop's dead-pid check, mid-lock
                entered.set()
                release.wait(15)
            return real_kill(pid, sig)

        recorded = []
        with patch.object(wizard.os, "kill", hooked):
            stopper = threading.Thread(target=lambda:
                                       wizard.main(["--stop"]), daemon=True)
            stopper.start()
            self.assertTrue(entered.wait(5), "--stop never checked the stale pid")
            writer = threading.Thread(
                target=lambda: recorded.append(wizard.record(srv, {"api_version": 1})),
                daemon=True)
            writer.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline and writer.is_alive():
                self.assertEqual(json.loads(path.read_text())["pid"], dead,
                                 "record() must wait on the lock, not write under it")
                time.sleep(0.02)
            self.assertTrue(writer.is_alive(), "record() did not wait on the lock")
            release.set()
            stopper.join(10)
            writer.join(10)
        self.assertEqual(recorded, [json.loads(path.read_text())["url"]],
                         "the new record() must survive --stop's stale cleanup")
        self.assertEqual(json.loads(path.read_text())["pid"], os.getpid())

    def test_stop_halts_a_running_console(self):
        proc, rec = self.spawn_console()
        with patch("builtins.print") as out:
            self.assertIsNone(wizard.main(["--stop"]))
        self.assertIn(f"musehive stopped (pid {proc.pid})", out.call_args[0][0])
        self.assertEqual(proc.wait(timeout=10), 0)
        self.assertFalse(wizard.state_path().exists())

    def test_stop_reports_a_step_in_flight(self):
        slow = Path(self.dir.name) / "slow.toml"
        slow.write_text('steps = [{id = "slow", group = "B", title = "Slow",'
                        ' check = "exit 1", run = "sleep 5; echo done", timeout = 10}]\n')
        proc, rec = self.spawn_console(slow)
        u = urlsplit(rec["url"])
        tok = parse_qs(u.query)["token"][0]
        base = f"http://127.0.0.1:{u.port}"
        t = threading.Thread(target=lambda: post(base, tok, "/api/run/slow"), daemon=True)
        t.start()
        time.sleep(0.5)                     # ample time for the run to hold the lock
        try:
            with self.assertRaises(SystemExit) as e:
                wizard.main(["--stop"])
            self.assertIn("still running", str(e.exception.code))
            self.assertIsNone(proc.poll(), "a refused stop must not kill the console")
        finally:
            t.join(timeout=10)

    def test_demo_console_serves_a_demo_hive(self):
        """`wizard.py --demo --no-open` prints its tokenized URL, records a demo
        mode, serves a clearly labeled demo hive, and dies on SIGTERM."""
        proc, rec = self.spawn_console(extra=("--demo",))
        line = proc.stdout.readline()
        self.assertIn("http://127.0.0.1:", line)
        self.assertIn("token=", line)
        self.assertTrue(rec["mode"]["demo"])
        u = urlsplit(rec["url"])
        tok = parse_qs(u.query)["token"][0]
        d = {}
        for _ in range(40):     # demo lanes land asynchronously; wait for pane bees
            d = get_json(f"http://127.0.0.1:{u.port}", tok, "/api/hive")
            if any(b["id"].startswith("pane-") for b in d["bees"]):
                break
            time.sleep(0.05)
        self.assertEqual(d["mode"], "demo")
        self.assertTrue(any(b["id"].startswith("pane-") for b in d["bees"]))
        proc.terminate()
        proc.wait(timeout=10)
        self.assertIsNotNone(proc.returncode)


class DemoSnapshotTest(unittest.TestCase):
    """docs/demo/index.html: the checked-in static snapshot stays self-contained and
    clean — gated by the same validate_demo_html() make_demo writes it under."""

    def test_demo_static_snapshot(self):
        page = REPO / "docs" / "demo" / "index.html"
        self.assertTrue(page.is_file(), "missing — regenerate with `make demo`")
        text = page.read_text(encoding="utf-8")
        self.assertIn("const DEMO_JSON = ", text)         # embedded before the main script
        self.assertIn("Demo cockpit", text)               # demo <title>
        self.assertIn("DEMO", text)                       # the top-bar badge
        self.assertTrue(text.rstrip().endswith("</html>"))
        d = make_demo.validate_demo_html(text)
        self.assertEqual(d.get("mode"), "demo")
        self.assertTrue(d.get("bees"), "the snapshot must carry the demo hive bees")

    def test_validator_rejects_tampered_snapshots(self):
        text = (REPO / "docs" / "demo" / "index.html").read_text(encoding="utf-8")
        tampered = [text.replace('"mode":"demo","needs_you"', '"mode":"live","needs_you"'),
                    text.replace('{"bees"', '{"sneak":1,"bees"', 1),
                    text.replace("</html>", "musetee" + "/other-repo</html>"),
                    text.split("const DEMO_JSON = ", 1)[0]]
        for bad in tampered:
            with self.subTest(), self.assertRaises(SystemExit):
                make_demo.validate_demo_html(bad)


class PrivateRefScanTest(unittest.TestCase):
    """Tracked files stay free of private repo names, machine names and personal paths.

    The canonical pattern list lives in tools/make_demo.py — the same publication
    gate the demo snapshot is generated with — so this test and the generator can
    never drift. The patterns cover classes of leak (sibling repositories of the
    public account, personal path shapes, the private companion checkouts) so this
    test source stays publishable without embedding real literals."""

    PRIVATE_PATTERNS = make_demo.PRIVATE_PATTERNS

    @classmethod
    def hits(cls, blob):
        return make_demo.scan_hits(blob)

    def test_patterns_fire_on_synthetic_leaks(self):
        """The patterns must actually catch leaks: proven on synthetic samples built
        by concatenation, so the banned strings never appear in this file's bytes."""
        j = lambda *parts: "".join(parts).encode()
        leaks = [
            j("musetee", "/other-repo"),
            j("musetee", "/musehive", "-dev"),
            j("musetee", "/muse-swarm", "-archive"),
            j("the ", "agent", "-memory", " checkout"),
            j("see ", "agent", "_console", "-dev notes"),
            j("~/.config/", "museos", "-config", "/m.toml"),
            j("/home/", "someone", "/projects/", "tool"),
            j("/home/", "u", "/worktrees/", "x"),
            j("~/", "projects", "/notes"),
            j("~/", "worktrees", "/hive"),
            j("cloned ", "projects", "/tools", "/x"),
        ]
        for leak in leaks:
            self.assertTrue(self.hits(leak), leak)
        clean = [
            b"musetee/musehive", b"musetee/musehive.git extra",
            b"gh repo clone musetee/musehive",
            b"musetee/muse-swarm",
            b"~/.local/state/my-rules/sessions",
            b"~/.config/museos/musehive-steps.toml",
            b"Formerly agent-console.",
            b"~/.claude/skills",
        ]
        for blob in clean:
            self.assertEqual(self.hits(blob), [], blob)

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_tracked_files_are_clean(self):
        out = subprocess.run(["git", "ls-files"], cwd=REPO, capture_output=True, text=True, check=True)
        files = out.stdout.split()
        for expected in ("steps.toml", "wizard.py", "index.html", "README.md"):
            self.assertIn(expected, files)
        bad = [f"{name}: {p}" for name in files
               for p in self.hits((REPO / name).read_bytes())]
        self.assertEqual(bad, [])
