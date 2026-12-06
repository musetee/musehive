"""Tests for scripts/gpu_status.py and its thin seam in hive.py / index.html."""
import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parent
SCRIPT = REPO / "scripts" / "gpu_status.py"
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

import gpu_status as gs
import hive
import test_hive

NOW = 1_800_000_000
ALIAS, REG_DIR = "secret-gpu-alias", "/srv/hidden-registry-dir"
RUN_DIR, TOKEN = "/srv/run/zz-secret-run", "tok-abc123secret"
NVSMI = ("0, NVIDIA RTX A6000, 30720, 49140, 87\n"
         "1, NVIDIA RTX A6000, 18432, 49140, 64\n"
         "2, NVIDIA RTX A6000, 512, 49140, 0\n"
         "3, NVIDIA RTX A6000, 3, 49140, 0\n")


def lock(gpu, project="atlas-recon", age_min=None, **extra):
    rec = {"gpu": gpu, "project": project, "name": "sweep-04", "department": "imaging",
           "run_dir": RUN_DIR, "file": f"{REG_DIR}/gpu{gpu}.json", "token": TOKEN,
           "ssh_host": ALIAS, **extra}
    if age_min is not None:
        rec["started_unix"] = NOW - age_min * 60
    return rec


def host(hid="lab-gpu-a", transport="ssh_linux", **kw):
    h = {"id": hid, "label": "Lab GPU A", "transport": transport}
    if transport != "local":
        h["ssh_host"] = ALIAS
    h.update(kw)
    return h


def config(*hosts, **top):
    return {"version": 1, "busy_mem_mib": 4000, "busy_util_pct": 20,
            "hosts": list(hosts) or [host()], **top}


class FakeRun:
    def __init__(self, out="", rc=0, exc=None):
        self.out, self.rc, self.exc, self.calls = out, rc, exc, []

    def __call__(self, argv, timeout):
        self.calls.append((argv, timeout))
        if self.exc:
            raise self.exc
        return self.rc, self.out


def cli(argv, run=None, env=None, now=NOW):
    out, err = io.StringIO(), io.StringIO()
    code = gs.main(argv, run=run or FakeRun(), env=env or {}, out=out, err=err, now=now)
    return code, out.getvalue(), err.getvalue()


class ConfigTest(unittest.TestCase):
    def test_resolution_order(self):
        env = {"MUSEHIVE_GPU_CONFIG": "/env/gpus.json", "XDG_CONFIG_HOME": "/xdg"}
        self.assertEqual(gs.config_path("/flag/g.json", env), Path("/flag/g.json"))
        self.assertEqual(gs.config_path(None, env), Path("/env/gpus.json"))
        self.assertEqual(gs.config_path(None, {"XDG_CONFIG_HOME": "/xdg"}),
                         Path("/xdg/swarm-hive/gpus.json"))
        self.assertEqual(gs.config_path(None, {"XDG_CONFIG_HOME": "relative"}),
                         Path.home() / ".config" / "swarm-hive" / "gpus.json")

    def test_cli_flag_beats_env(self):
        with tempfile.TemporaryDirectory() as td:
            good, bad = Path(td, "good.json"), Path(td, "bad.json")
            good.write_text(json.dumps(config(host(transport="local"))))
            bad.write_text("not json")
            run = FakeRun(NVSMI)
            code, out, _ = cli(["list", "--hive-json", "--config", str(good)], run,
                               env={"MUSEHIVE_GPU_CONFIG": str(bad)})
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out)["status"], "ok")
            code, out, _ = cli(["list", "--hive-json"], run,
                               env={"MUSEHIVE_GPU_CONFIG": str(bad)})
            self.assertEqual(json.loads(out)["reason"], "config_invalid")
            code, out, _ = cli(["list", "--hive-json"], run, env={"XDG_CONFIG_HOME": td})
            self.assertEqual(json.loads(out)["status"], "unavailable")
            Path(td, "swarm-hive").mkdir()
            Path(td, "swarm-hive", "gpus.json").write_text(json.dumps(config(host(transport="local"))))
            code, out, _ = cli(["list", "--hive-json"], run, env={"XDG_CONFIG_HOME": td})
            self.assertEqual(json.loads(out)["status"], "ok")

    def test_unconfigured_is_unavailable_and_exit_zero(self):
        run = FakeRun()
        code, out, err = cli(["list", "--hive-json"], run, env={"XDG_CONFIG_HOME": "/nonexistent"})
        self.assertEqual(code, 0, err)
        data = json.loads(out)
        self.assertEqual({k: data[k] for k in ("status", "configured", "hosts")},
                         {"status": "unavailable", "configured": False, "hosts": []})
        self.assertTrue(data["observed_at"])
        self.assertEqual(run.calls, [])
        code, out, _ = cli(["list"], run, env={"XDG_CONFIG_HOME": "/nonexistent"})
        self.assertEqual(code, 0)
        self.assertIn("not configured", out)

    def test_rejects_invalid_and_injection(self):
        bad = [
            {"version": 2, "hosts": [host()]},
            {"version": True, "hosts": [host()]},
            ["not", "an", "object"],
            config(busy_mem_mib=-1), config(busy_util_pct=101), config(busy_util_pct="20"),
            {"version": 1, "hosts": []},
            config(*[host(f"h{i}") for i in range(9)]),
            config(host("Bad ID")), config(host("-lead")),
            config(host(), host()),
            config(host(transport="telnet")),
            config(host(ssh_host="-oProxyCommand=touch pwned")),
            config(host(ssh_host="-oProxyCommand")),
            config(host(ssh_host="a b")), config(host(ssh_host="x;id")),
            config(host(ssh_host="$(id)")),
            config({"id": "lab-gpu-a", "transport": "ssh_linux"}),
            config(host(transport="local", ssh_host=ALIAS)),
            config(host(registry_dir="/srv/reg; rm -rf x")),
            config(host(registry_dir="/srv/reg|cat")),
            config(host(registry_dir="/srv/reg && id")),
            config(host(registry_dir="/srv/$HOME")),
            config(host(registry_dir="/srv/`id`")),
            config(host(registry_dir="C:\\reg'; calc; '")),
            config(host(registry_dir='/srv/"x"')),
            config(host(transport="ssh_windows", registry_dir="C:\\reg\u2019; calc; \u2018")),
            config(host(transport="ssh_windows", registry_dir="C:\\reg\u201c x \u201d")),
            config(host(registry_dir="/srv/a\u201ab\u201b")),
            config(host(registry_dir="/srv/a\u2028b")),
            config(host(registry_dir="/srv/a\u2029b")),
            config(host(registry_dir="/srv/a\nb")),
            config(host(registry_dir="/srv/a\x07b")),
            config(host(registry_dir="")),
            config(host(timeout_s=0)), config(host(timeout_s=99)),
            config(host(regsitry_dir="/srv/typo")),
            config(sneaky=1),
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(gs.ConfigError) as cm:
                gs.validate_config(data)
            self.assertNotIn("pwned", str(cm.exception))
            self.assertNotIn(ALIAS, str(cm.exception))

    def test_accepts_valid_and_comments(self):
        cfg = gs.validate_config(config(
            host("box-a", transport="local", registry_dir="~/gpu-registry"),
            host("box-b", ssh_host="user@gpu-b.lab", registry_dir="/srv/reg dir"),
            host("box-c", transport="ssh_windows", registry_dir="C:\\Users\\lab\\gpu-registry"),
            _comment="three boxes"))
        self.assertEqual([h["transport"] for h in cfg["hosts"]],
                         ["local", "ssh_linux", "ssh_windows"])
        self.assertIsNone(cfg["hosts"][0]["ssh_host"])
        self.assertEqual(cfg["hosts"][0]["timeout_s"], 6)

    def test_invalid_config_payload_names_field_not_value(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td, "g.json")
            p.write_text(json.dumps(config(host(ssh_host="-oProxyCommand=evil"))))
            code, out, _ = cli(["list", "--hive-json", "--config", str(p)])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual((data["status"], data["reason"]), ("error", "config_invalid"))
            self.assertIn("hosts[0].ssh_host", data["detail"])
            self.assertNotIn("evil", out)
            self.assertNotIn(td, out)
            code, _, err = cli(["list", "--config", str(p)])
            self.assertEqual(code, 2)
            self.assertIn("ssh_host", err)


class ParseTest(unittest.TestCase):
    def test_nvidia_smi_csv(self):
        rows = gs.parse_nvidia_smi(
            "1, NVIDIA GeForce RTX 4090, 8192, 24564, 42\n"
            "0, Tesla, V100, 100, 16384, [N/A]\n"
            "garbage line\n"
            "x, bad, 1, 2, 3\n"
            "1, duplicate, 1, 2, 3\n")
        self.assertEqual(rows, [
            {"index": 0, "name": "Tesla, V100", "mem_used_mib": 100,
             "mem_total_mib": 16384, "util_pct": None},
            {"index": 1, "name": "NVIDIA GeForce RTX 4090", "mem_used_mib": 8192,
             "mem_total_mib": 24564, "util_pct": 42}])
        self.assertEqual(gs.parse_nvidia_smi(""), [])

    def test_registry_single_array_ndjson_concat_and_junk(self):
        one = json.dumps(lock(0, age_min=30))
        arr = json.dumps([lock(1, age_min=5), {"no": "gpu"}, "str"])
        nd = json.dumps(lock(2, age_min=120)) + "\n" + json.dumps(lock(3, age_min=1))
        concat = json.dumps(lock(4)) + json.dumps(lock(5))
        locks = gs.parse_registry("\n".join([one, arr, "{broken json", nd, concat]), NOW)
        self.assertEqual([lk["gpu"] for lk in locks], [0, 1, 2, 3, 4, 5])
        self.assertEqual(locks[0]["age_hours"], 0.5)
        self.assertIsNone(locks[4]["age_hours"])
        for lk in locks:
            self.assertEqual(set(lk), {"gpu", "project", "name", "department",
                                       "started_unix", "age_hours"})
        self.assertEqual(gs.parse_registry(json.dumps({**lock(0), "age_hours": 2.25}), NOW)[0]
                         ["age_hours"], 2.25)
        self.assertEqual(gs.parse_registry(json.dumps({"gpu": "1", "project": REG_DIR}), NOW)
                         [0]["project"], "hidden-registry-dir")
        self.assertEqual(gs.parse_registry("", NOW), [])
        self.assertEqual(gs.parse_registry("[[[", NOW), [])

    def test_local_registry_reads_files_and_skips_unreadable(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "gpu0.json").write_text(json.dumps(lock(0, age_min=60)))
            Path(td, "gpu1.json").write_text(json.dumps([lock(1, age_min=60)]))
            Path(td, "gpu2.json").mkdir()              # unreadable as a file
            Path(td, "other.json").write_text(json.dumps(lock(7)))
            locks = gs.parse_registry(gs.read_local_registry(td), NOW)
            self.assertEqual([lk["gpu"] for lk in locks], [0, 1])
            self.assertEqual(gs.read_local_registry(str(Path(td, "missing"))), "")
            self.assertEqual(gs.read_local_registry(None), "")


class ClassifyTest(unittest.TestCase):
    def state(self, used, util, lk=None):
        row = {"index": 0, "mem_used_mib": used, "util_pct": util}
        return gs.classify(row, lk, 4000, 20)

    def test_four_states_and_edges(self):
        old, fresh = {"age_hours": 1.0}, {"age_hours": 9.9 / 60}
        self.assertEqual(self.state(3999, 19), "free")
        self.assertEqual(self.state(4000, 0), "rogue")
        self.assertEqual(self.state(0, 20), "rogue")
        self.assertEqual(self.state(None, None), "free")
        self.assertEqual(self.state(4000, 0, old), "claimed")
        self.assertEqual(self.state(0, 20, old), "claimed")
        self.assertEqual(self.state(0, 0, fresh), "claimed")
        self.assertEqual(self.state(0, 0, {"age_hours": 10 / 60}), "idle_locked")
        self.assertEqual(self.state(3999, 19, old), "idle_locked")
        self.assertEqual(self.state(0, 0, {"age_hours": None}), "idle_locked")

    def test_recent_lock_uses_unrounded_age(self):
        locks = gs.parse_registry(json.dumps(lock(0, age_min=9.5)), NOW)
        row = {"index": 0, "name": "x", "mem_used_mib": 0, "mem_total_mib": 1, "util_pct": 0}
        gpus, _ = gs.join_host([row], locks, 4000, 20)
        self.assertEqual(gpus[0]["state"], "claimed")
        self.assertEqual(gpus[0]["owner"]["age_hours"], 0.2)
        gpus, _ = gs.join_host([row], gs.parse_registry(json.dumps(lock(0, age_min=10.5)), NOW),
                               4000, 20)
        self.assertEqual(gpus[0]["state"], "idle_locked")

    def test_join_through_ssh_linux(self):
        reg = json.dumps(lock(0, age_min=200)) + "\n" + json.dumps(lock(2, "drift-eval", age_min=600))
        run = FakeRun(NVSMI + gs.REG_MARK + "\n" + reg)
        payload = gs.collect(gs.validate_config(config(host(registry_dir=REG_DIR))), run, NOW)
        h = payload["hosts"][0]
        self.assertEqual([g["state"] for g in h["gpus"]],
                         ["claimed", "rogue", "idle_locked", "free"])
        self.assertEqual(h["counts"], {"rogue": 1, "claimed": 1, "idle_locked": 1, "free": 1})
        self.assertEqual(h["gpus"][2]["owner"]["project"], "drift-eval")
        argv, timeout = run.calls[0]
        self.assertEqual(argv[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6", "-T"])
        self.assertEqual(argv[6], ALIAS)
        self.assertEqual(len(argv), 8)
        self.assertIn("nvidia-smi --query-gpu=index,name,memory.used,memory.total,"
                      "utilization.gpu --format=csv,noheader,nounits", argv[7])
        self.assertIn(f"cat -- {REG_DIR}/gpu*.json", argv[7])
        self.assertEqual(timeout, 6 + gs.PROC_GRACE_S)

    def test_ssh_windows_uses_encoded_powershell(self):
        run = FakeRun(NVSMI + gs.REG_MARK + "\n")
        cfg = gs.validate_config(config(host(transport="ssh_windows",
                                             registry_dir="C:\\Users\\lab\\gpu registry")))
        self.assertEqual(gs.collect(cfg, run, NOW)["status"], "ok")
        remote = run.calls[0][0][-1]
        prefix = "powershell -NoProfile -NonInteractive -EncodedCommand "
        self.assertTrue(remote.startswith(prefix))
        script = base64.b64decode(remote[len(prefix):]).decode("utf-16-le")
        b64 = base64.b64encode("C:\\Users\\lab\\gpu registry".encode("utf-8")).decode()
        self.assertIn("$d = [System.Text.Encoding]::UTF8.GetString("
                      f"[Convert]::FromBase64String('{b64}'))", script)
        self.assertNotIn("gpu registry", script)
        self.assertIn("-LiteralPath $d", script)
        self.assertIn("nvidia-smi --query-gpu=", script)
        self.assertNotIn(" ", remote[len(prefix):])

    def test_local_transport_runs_nvidia_smi_without_shell(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "gpu1.json").write_text(json.dumps(lock(1, age_min=1)))
            run = FakeRun(NVSMI)
            cfg = gs.validate_config(config(host(transport="local", registry_dir=td)))
            h = gs.collect(cfg, run, NOW)["hosts"][0]
        self.assertEqual(run.calls[0][0][0], "nvidia-smi")
        self.assertEqual(h["gpus"][1]["state"], "claimed")

    def test_partial_errors_are_fixed_codes(self):
        class PerHost:
            def __call__(self, argv, timeout):
                target = argv[6] if argv[0] == "ssh" else "local"
                return {"alias-ok": (0, NVSMI + gs.REG_MARK),
                        "alias-down": (255, "ssh: connect to host secret refused\n"),
                        "alias-nv": (9, "")}[target]
        cfg = gs.validate_config(config(host("ok", ssh_host="alias-ok"),
                                        host("down", ssh_host="alias-down"),
                                        host("nv", ssh_host="alias-nv")))
        payload = gs.collect(cfg, PerHost(), NOW)
        self.assertEqual(payload["status"], "partial")
        self.assertEqual([(h["status"], h.get("reason")) for h in payload["hosts"]],
                         [("ok", None), ("error", "ssh_unreachable"),
                          ("error", "nvidia_smi_failed")])
        self.assertNotIn("refused", json.dumps(payload))
        missing = lambda argv, timeout: gs.run_argv(["/nonexistent-binary-xyz"], 1)
        self.assertEqual(gs.host_payload(cfg["hosts"][0], cfg, missing)["reason"],
                         "transport_error")
        out = gs.collect(gs.validate_config(config(host(ssh_host="alias-ok"))),
                         FakeRun(gs.REG_MARK), NOW)
        self.assertEqual((out["status"], out["hosts"][0]["reason"]), ("error", "no_gpus"))

    def test_real_timeout_maps_to_code(self):
        with self.assertRaises(gs.HostError) as cm:
            gs.run_argv([sys.executable, "-c", "import time; time.sleep(5)"], 0.2)
        self.assertEqual(cm.exception.code, "timeout")


class ScrubTest(unittest.TestCase):
    def test_hive_json_never_carries_secrets(self):
        reg = "\n".join(json.dumps(lock(i, project=p, age_min=30)) for i, p in
                        ((0, f"{ALIAS} job"), (1, f"x {REG_DIR}/atlas"), (2, "drift-eval")))
        with tempfile.TemporaryDirectory() as td:
            cfgp = Path(td, "gpus.json")
            cfgp.write_text(json.dumps(config(host(registry_dir=REG_DIR),
                                              host("box-b", transport="ssh_windows",
                                                   ssh_host="alias-two", registry_dir="D:\\secret-reg"))))
            run = FakeRun(NVSMI + gs.REG_MARK + "\n" + reg)
            code, out, _ = cli(["list", "--hive-json", "--config", str(cfgp)], run)
        self.assertEqual(code, 0)
        for secret in (ALIAS, "alias-two", REG_DIR, "hidden-registry-dir/", "secret-reg",
                       RUN_DIR, "zz-secret-run", TOKEN, "gpu0.json", td,
                       '"ssh_host"', '"registry_dir"', '"run_dir"', '"file"', '"token"',
                       '"started_unix"'):
            self.assertNotIn(secret, out, secret)
        data = json.loads(out)
        self.assertEqual(data["hosts"][0]["gpus"][2]["owner"]["project"], "drift-eval")

    def test_scrub_spares_structural_fields(self):
        reg = (json.dumps(lock(0, project="gpu free job", age_min=30)) + "\n"
               + json.dumps(lock(2, age_min=600)))
        cfg = gs.validate_config(config(host("gpu-box", label="Lab gpu box", ssh_host="gpu"),
                                        host("spare", ssh_host="free")))
        payload = gs.collect(cfg, FakeRun(NVSMI + gs.REG_MARK + "\n" + reg), NOW)
        self.assertEqual([h["id"] for h in payload["hosts"]], ["gpu-box", "spare"])
        self.assertEqual([h["status"] for h in payload["hosts"]], ["ok", "ok"])
        for h in payload["hosts"]:
            self.assertEqual([g["state"] for g in h["gpus"]],
                             ["claimed", "rogue", "idle_locked", "free"])
            self.assertEqual(h["counts"], {"rogue": 1, "claimed": 1, "idle_locked": 1, "free": 1})
            self.assertEqual(h["gpus"][0]["owner"]["project"], "… … job")
        self.assertEqual(payload["hosts"][0]["label"], "Lab … box")
        self.assertEqual(payload["source"], "config")

    def test_demo_is_deterministic_and_covers_all_states(self):
        code, out, _ = cli(["list", "--hive-json", "--demo"],
                           FakeRun(exc=AssertionError("demo must not run anything")),
                           env={"MUSEHIVE_GPU_CONFIG": "/nonexistent"})
        self.assertEqual(code, 0)
        data = json.loads(out)
        h = data["hosts"][0]
        self.assertEqual((data["source"], h["label"]), ("demo", "Lab GPU A"))
        self.assertEqual([g["state"] for g in h["gpus"]],
                         ["claimed", "rogue", "idle_locked", "free"])
        self.assertEqual({g["owner"]["project"] for g in h["gpus"] if g["owner"]},
                         {"atlas-recon", "drift-eval"})
        data.pop("observed_at")
        again = json.loads(cli(["list", "--hive-json", "--demo"])[1])
        again.pop("observed_at")
        self.assertEqual(data, again)


class HiveSeamTest(unittest.TestCase):
    IDLE = {"status": "unavailable", "configured": False, "hosts": []}

    def collect(self, payload, script=SCRIPT):
        calls = []

        def run(argv, timeout):
            calls.append(argv)
            return json.dumps(payload)
        return hive.collect_gpus({"gpu_script": script, "run": run}), calls

    def test_allowlist_strips_unexpected_keys(self):
        payload = gs.demo_payload()
        payload["evil"] = ALIAS
        h = payload["hosts"][0]
        h.update(ssh_host=ALIAS, registry_dir=REG_DIR, label="Lab GPU A")
        h["gpus"][0].update(run_dir=RUN_DIR, token=TOKEN)
        h["gpus"][0]["owner"].update(file="/srv/x/gpu0.json", started_unix=1)
        h["gpus"][1]["name"] = "/srv/leak/path"
        h["gpus"].append({"index": 9, "state": "bogus"})
        payload["hosts"].append({"id": "Bad Id!", "status": "ok"})
        payload["hosts"].append({"id": "down-box", "label": "Down", "status": "error",
                                 "reason": f"ssh {ALIAS} refused"})
        out, calls = self.collect(payload)
        self.assertEqual(calls[0][-2:], ["list", "--hive-json"])
        blob = json.dumps(out)
        for secret in (ALIAS, REG_DIR, RUN_DIR, TOKEN, "gpu0.json", "/srv/leak",
                       "started_unix", "evil", "bogus", "Bad Id"):
            self.assertNotIn(secret, blob)
        self.assertEqual(set(out), {"status", "configured", "source", "thresholds", "hosts"})
        self.assertEqual(out["status"], "partial")
        self.assertEqual(set(out["hosts"][0]), {"id", "label", "status", "gpus", "counts"})
        self.assertEqual(set(out["hosts"][0]["gpus"][0]),
                         {"index", "name", "mem_used_mib", "mem_total_mib", "util_pct",
                          "state", "owner"})
        self.assertEqual(len(out["hosts"][0]["gpus"]), 4)
        self.assertEqual(out["hosts"][1]["reason"], "transport_error")

    def test_caps_hosts_and_gpus(self):
        g = {"index": 0, "state": "free", "mem_used_mib": 1, "mem_total_mib": 2, "util_pct": 0}
        payload = {"status": "ok", "source": "config",
                   "hosts": [{"id": f"h{i}", "status": "ok",
                              "gpus": [dict(g, index=j) for j in range(40)]} for i in range(20)]}
        out, _ = self.collect(payload)
        self.assertEqual(len(out["hosts"]), hive.MAX_GPU_HOSTS)
        self.assertEqual(len(out["hosts"][0]["gpus"]), hive.MAX_GPUS)

    def test_missing_script_and_unavailable_are_idle(self):
        for script in (None, "", REPO / "scripts" / "no_such_gpu_status.py"):
            out, calls = self.collect(gs.demo_payload(), script)
            self.assertEqual((out, calls), (self.IDLE, []), script)
        self.assertEqual(hive.collect_gpus({}), self.IDLE)
        self.assertEqual(self.collect({"status": "unavailable"})[0], self.IDLE)
        self.assertEqual(self.collect(["x"])[0], self.IDLE)
        out, _ = self.collect({"status": "error", "hosts": [], "reason": "config_invalid",
                               "detail": "hosts[0].ssh_host is missing or invalid"})
        self.assertEqual(out["reason"], "config_invalid")
        out, _ = self.collect({"status": "error", "hosts": [], "detail": f"bad {REG_DIR}"})
        self.assertNotIn("detail", out)

    def test_script_failure_never_leaks_its_text(self):
        def boom(argv, timeout):
            raise RuntimeError(f"exit 1 {REG_DIR} {ALIAS}")
        with self.assertRaises(RuntimeError) as cm:
            hive.collect_gpus({"gpu_script": SCRIPT, "run": boom})
        self.assertEqual(str(cm.exception), "gpu status script failed (RuntimeError)")
        cache = hive.HiveCache({"gpus": {"fn": hive.collect_gpus, "ttl": 60, "pool": "fast"}},
                               ctx={"gpu_script": SCRIPT, "run": boom})
        self.addCleanup(cache.close)
        data = cache.get()
        for _ in range(50):
            if data["sources"]["gpus"]["status"] != "collecting":
                break
            data = cache.get()
        self.assertEqual(data["gpus"]["reason"], "collector_failed")
        self.assertNotIn(ALIAS, json.dumps(data))

    def test_registered_in_live_and_demo(self):
        self.assertEqual(hive.default_ctx(env={})["gpu_script"], SCRIPT)
        live = hive.live_cache()
        self.addCleanup(live.close)
        src = live.sources["gpus"]
        self.assertIs(src.fn, hive.collect_gpus)
        self.assertEqual((src.ttl, src.pool), (hive.BOARD_TTL, "slow"))
        demo = hive.live_cache(demo=True)
        self.addCleanup(demo.close)
        self.assertIs(demo.sources["gpus"].fn, hive._demo_gpus)
        self.assertEqual((demo.sources["gpus"].ttl, demo.sources["gpus"].pool),
                         (hive.SLOW_TTL, "fast"))

    def test_demo_through_real_script(self):
        out = hive._demo_gpus({})
        self.assertEqual((out["status"], out["source"]), ("ok", "demo"))
        self.assertEqual([g["state"] for g in out["hosts"][0]["gpus"]],
                         ["claimed", "rogue", "idle_locked", "free"])

    def test_real_script_unconfigured_through_the_seam(self):
        def run(argv, timeout):
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                                  env={"XDG_CONFIG_HOME": "/nonexistent", "PATH": ""})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return proc.stdout
        self.assertEqual(hive.collect_gpus({"gpu_script": SCRIPT, "run": run}), self.IDLE)

    def test_payload_reaches_snapshot(self):
        cache = hive.HiveCache({"gpus": {"fn": hive._demo_gpus, "ttl": 60, "pool": "fast"}})
        self.addCleanup(cache.close)
        data = cache.get()
        for _ in range(50):
            if data["sources"]["gpus"]["status"] != "collecting":
                break
            data = cache.get()
        self.assertEqual(data["gpus"]["hosts"][0]["label"], "Lab GPU A")
        empty = hive.HiveCache({})
        self.addCleanup(empty.close)
        self.assertEqual(empty.get()["gpus"], self.IDLE)


GPU_UI_CHECKS = r"""
const walk = (n, f) => {
  if (n && typeof n === 'object') { f(n); (n.children || []).forEach(c => walk(c, f)); }
};
const classes = root => { const out = []; walk(root, n => { if (n.className) out.push(n.className); }); return out; };
const demo = DEMO_GPUS;
assert.strictEqual(api.getLang(), 'en');
api.renderGpus({ gpus: { status: 'unavailable', configured: false, hosts: [] } });
assert.strictEqual(api.gpuPanel().hidden, true, 'unconfigured must stay hidden');
api.renderGpus({});
assert.strictEqual(api.gpuPanel().hidden, true);
api.renderGpus({ gpus: demo });
const p = api.gpuPanel();
assert.strictEqual(p.hidden, false);
const txt = p.textContent;
for (const s of ['GPU status', 'Lab GPU A', 'GPU 0', 'RTX A6000', 'UNREGISTERED', 'CLAIMED · IDLE',
                 'CLAIMED', 'FREE', 'atlas-recon', 'drift-eval', '30.0 / 48.0 GB', '87%', '26.5h',
                 '1 unregistered · 1 claimed · 1 idle lock · 1 free'])
  assert.ok(txt.includes(s), 'missing EN text: ' + s);
assert.ok(!txt.includes('NVIDIA'), 'model name is shortened');
const cls = classes(p);
assert.ok(cls.includes('gpu-card gs-rogue'), 'rogue card carries the red class');
assert.ok(cls.includes('gpu-card gs-idle_locked'));
assert.ok(cls.includes('gpu-card gs-claimed'));
assert.ok(cls.includes('gpu-card gs-free'));
assert.ok(cls.includes('hot'), 'rogue count is highlighted');
api.setLang('zh');
api.renderGpus({ gpus: demo });
const zh = api.gpuPanel().textContent;
for (const s of ['GPU 状态', '未登记占卡', '已锁低载', '已登记', '空闲', '1 未登记'])
  assert.ok(zh.includes(s), 'missing ZH text: ' + s);
api.renderGpus({ gpus: { status: 'partial', configured: true, hosts: [
  { id: 'down', label: 'Down Box', status: 'error', reason: 'ssh_unreachable', gpus: [], counts: {} }] } });
assert.match(api.gpuPanel().textContent, /SSH 连不上/);
api.setLang('en');
api.renderGpus({ gpus: { status: 'error', configured: true, hosts: [], reason: 'config_invalid' } });
assert.match(api.gpuPanel().textContent, /Config invalid/);
api.renderGpus({ gpus: { status: 'unavailable', configured: false, hosts: [] } });
assert.strictEqual(api.gpuPanel().hidden, true);
console.log('gpu checks passed');
"""


@unittest.skipUnless(shutil.which("node"), "node needed for the DOM-stub harness")
class GpuUiTest(unittest.TestCase):
    def test_strip_labels_states_and_hidden(self):
        stubs, marker, _ = test_hive.HIVE_UI_HARNESS.partition("const calm")
        self.assertTrue(marker, "the DOM stubs in test_hive.py moved")
        demo = hive.collect_gpus({"run": lambda a, timeout: json.dumps(gs.demo_payload()),
                                  "gpu_script": SCRIPT})
        checks = GPU_UI_CHECKS.replace("DEMO_GPUS", json.dumps(demo))
        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "harness.js"
            harness.write_text(stubs + checks, encoding="utf-8")
            out = subprocess.run(["node", str(harness), str(REPO / "index.html")],
                                 capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("gpu checks passed", out.stdout)


class GpuRendererSourceTest(unittest.TestCase):
    def test_no_innerhtml_in_gpu_renderer(self):
        src = (REPO / "index.html").read_text(encoding="utf-8")
        body = src[src.index("const GPU_STATES"):src.index("function renderDock")]
        self.assertNotIn("innerHTML", body)
        self.assertIn("sectionChanged('gpus'", body)


if __name__ == "__main__":
    unittest.main()
