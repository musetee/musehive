"""Tests for wizard.py: run with `python3 -m unittest test_wizard.py`. Nothing here touches ~."""
import json, os, re, shutil, subprocess, tempfile, threading, time, unittest, urllib.error, urllib.request
from pathlib import Path

import wizard
from unittest.mock import patch

REPO = Path(wizard.__file__).resolve().parent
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


class PrivateRefScanTest(unittest.TestCase):
    """Tracked files stay free of private repo names, machine names and personal paths.

    The patterns cover classes of leak - sibling repositories of the public
    account, personal path shapes, the private companion checkouts - so this
    test source stays publishable without embedding real hostnames or private
    repository literals."""

    PRIVATE_PATTERNS = (
        r"musetee[/](?!musehive(?:[^a-z0-9-]|$))",          # only musehive itself is public
        r"agent[-_]?memory",                              # private notes repository
        r"agent[-_]?console[-_]?dev",                     # private companion repository
        r"museos[-_]?config",                             # private machine-config repository
        r"/home/[^/\s'\"]+/(?:projects|tools|worktrees)/",  # personal absolute paths
        r"~/(?:projects|worktrees)/",                     # home-relative personal paths
        r"projects[/]tools/",                             # private tools-checkout path
    )

    @classmethod
    def hits(cls, blob):
        return [p for p in cls.PRIVATE_PATTERNS if re.search(p.encode(), blob)]

    def test_patterns_fire_on_synthetic_leaks(self):
        """The patterns must actually catch leaks: proven on synthetic samples built
        by concatenation, so the banned strings never appear in this file's bytes."""
        j = lambda *parts: "".join(parts).encode()
        leaks = [
            j("musetee", "/other-repo"),
            j("musetee", "/musehive", "-dev"),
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
