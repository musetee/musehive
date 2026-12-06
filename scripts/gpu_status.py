"""GPU live status: nvidia-smi rows joined with gpu-registry locks, per GPU.

Optional, standalone and strictly read-only (stdlib only). Delete this file and
the GPU strip disappears; the hive then reports the source as unavailable.

Config file, first one that is set wins:
    --config PATH                                  command-line flag
    MUSEHIVE_GPU_CONFIG                            environment variable
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/gpus.json
A missing file means "not configured": `list --hive-json` prints an
`unavailable` payload and exits 0.

Config (version 1):
    {"version": 1, "busy_mem_mib": 4000, "busy_util_pct": 20,
     "hosts": [{"id": "lab-gpu-a", "label": "Lab GPU A",
                "transport": "local" | "ssh_linux" | "ssh_windows",
                "ssh_host": "<ssh alias>", "registry_dir": "<dir with gpu*.json>",
                "timeout_s": 6}]}
Keys starting with "_" are comments; any other unknown key is an error.

Per GPU (joined by nvidia-smi `index` and the lock's `gpu`):
    busy        mem_used_mib >= busy_mem_mib or util_pct >= busy_util_pct
    rogue       busy, no registry lock (unregistered use)
    claimed     lock, and busy or the lock is younger than 10 minutes
    idle_locked lock, not busy, lock at least 10 minutes old (or age unknown)
    free        not busy, no lock

SSH never prompts (`-o BatchMode=yes`), never runs through a local shell, and
`ssh_host` / `registry_dir` are validated before use. The hive payload carries
no ssh alias, directory, run path, file name or token; host errors are fixed
reason codes, never raw stderr.

Commands:
    list [--hive-json] [--demo] [--config PATH]
"""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import unicodedata

VERSION = 1
TRANSPORTS = ("local", "ssh_linux", "ssh_windows")
STATES = ("rogue", "claimed", "idle_locked", "free")
MAX_HOSTS, MAX_GPUS, MAX_LOCK_FILES = 8, 16, 32
MAX_REG_BYTES = 256 * 1024
RECENT_LOCK_MIN = 10
DEFAULT_MEM_MIB, DEFAULT_UTIL_PCT, DEFAULT_TIMEOUT = 4000, 20, 6
TIMEOUT_RANGE = (1, 30)
PROC_GRACE_S = 4
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
SSH_HOST_RE = re.compile(r"^[A-Za-z0-9._@-]+$")
BAD_DIR_CHARS = set("'\"`$;|&<>\n\r\u2018\u2019\u201a\u201b\u201c\u201d\u2028\u2029")
OWNER_TEXT = ("project", "name", "department")
HOST_KEYS = {"id", "label", "transport", "ssh_host", "registry_dir", "timeout_s"}
TOP_KEYS = {"version", "busy_mem_mib", "busy_util_pct", "hosts"}
REG_MARK = "___MUSEHIVE_GPU_REGISTRY___"
NVSMI_ARGS = ("--query-gpu=index,name,memory.used,memory.total,utilization.gpu",
              "--format=csv,noheader,nounits")
HOST_REASONS = ("ssh_unreachable", "timeout", "nvidia_smi_failed",
                "nvidia_smi_missing", "no_gpus", "transport_error")

DEMO_CONFIG = {"busy_mem_mib": DEFAULT_MEM_MIB, "busy_util_pct": DEFAULT_UTIL_PCT}
DEMO_HOST = {"id": "lab-gpu-a", "label": "Lab GPU A"}
DEMO_ROWS = (
    {"index": 0, "name": "NVIDIA RTX A6000", "mem_used_mib": 30720,
     "mem_total_mib": 49140, "util_pct": 87},
    {"index": 1, "name": "NVIDIA RTX A6000", "mem_used_mib": 18432,
     "mem_total_mib": 49140, "util_pct": 64},
    {"index": 2, "name": "NVIDIA RTX A6000", "mem_used_mib": 512,
     "mem_total_mib": 49140, "util_pct": 0},
    {"index": 3, "name": "NVIDIA RTX A6000", "mem_used_mib": 3,
     "mem_total_mib": 49140, "util_pct": 0},
)
DEMO_LOCKS = (
    {"gpu": 0, "project": "atlas-recon", "name": "recon-sweep-04",
     "department": "imaging", "age_hours": 3.2},
    {"gpu": 2, "project": "drift-eval", "name": "eval-hold",
     "department": "imaging", "age_hours": 26.5},
)


class ConfigError(Exception):
    """A config problem, named by position and field, never by value."""


class HostError(Exception):
    """One host failed; `code` is one of HOST_REASONS."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


# ---------- pure helpers -------------------------------------------------------

def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def clean_text(text, limit=48):
    flat = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c
                   for c in str(text or ""))
    return " ".join(flat.split())[:limit].strip()


def clean_field(value, limit=48):
    """A display string from a lock file: one line, and a path collapses to its
    last component so no directory ever reaches the page."""
    if not isinstance(value, str):
        return ""
    s = clean_text(value, 512)
    if re.search(r"[/\\]", s):
        s = next((p for p in reversed(re.split(r"[/\\]+", s)) if p.strip()), "")
    return clean_text(s.replace("~", ""), limit)


def _number(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _int_or_none(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str) and v.strip().isdigit():
        return int(v.strip())
    return None


def _cell_num(s):
    try:
        v = float(s.strip())
    except ValueError:
        return None
    return v if v == v and v >= 0 else None


def parse_nvidia_smi(text):
    """`index, name, memory.used, memory.total, utilization.gpu` rows → dicts.
    A name with commas survives; [N/A] cells read as None; junk lines are skipped."""
    rows, seen = [], set()
    for line in str(text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        idx = _int_or_none(parts[0])
        if idx is None or idx in seen or idx > 255:
            continue
        used, total, util = (_cell_num(p) for p in parts[-3:])
        if used is None and total is None:
            continue
        seen.add(idx)
        rows.append({"index": idx, "name": clean_text(", ".join(parts[1:-3]), 40),
                     "mem_used_mib": int(used) if used is not None else None,
                     "mem_total_mib": int(total) if total is not None else None,
                     "util_pct": int(min(util, 100)) if util is not None else None})
        if len(rows) >= MAX_GPUS:
            break
    return sorted(rows, key=lambda r: r["index"])


def _json_values(text):
    """Every JSON value in `text`: one object, an array, NDJSON or raw files
    concatenated back to back. A broken stretch is skipped, not fatal."""
    dec, pos, n = json.JSONDecoder(), 0, len(text)
    while pos < n:
        while pos < n and text[pos] in " \t\r\n\ufeff":
            pos += 1
        if pos >= n:
            break
        try:
            value, pos = dec.raw_decode(text, pos)
        except ValueError:
            nxt = [i for i in (text.find("{", pos + 1), text.find("[", pos + 1)) if i >= 0]
            if not nxt:
                break
            pos = min(nxt)
            continue
        yield value


def clean_lock(raw, now):
    """One lock record → only the safe fields, or None without a GPU index."""
    if not isinstance(raw, dict):
        return None
    gpu = _int_or_none(raw.get("gpu"))
    if gpu is None or not 0 <= gpu <= 255:
        return None
    started = _number(raw.get("started_unix"))
    age = _number(raw.get("age_hours"))
    if age is None and started is not None and started > 0:
        age = (now - started) / 3600.0
    lock = {"gpu": gpu, "project": clean_field(raw.get("project")),
            "name": clean_field(raw.get("name")),
            "department": clean_field(raw.get("department"), 32),
            "started_unix": int(started) if started is not None and started > 0 else None,
            "age_hours": max(age, 0.0) if age is not None else None}
    return lock


def parse_registry(text, now=None):
    """Registry text (one or many gpu*.json bodies) → safe lock dicts."""
    now = time.time() if now is None else now
    locks = []
    for value in _json_values(str(text or "")):
        for item in (value if isinstance(value, list) else [value]):
            if (lock := clean_lock(item, now)) is not None:
                locks.append(lock)
    return locks


def classify(row, lock, busy_mem_mib, busy_util_pct):
    used, util = row.get("mem_used_mib"), row.get("util_pct")
    busy = (used is not None and used >= busy_mem_mib) or \
           (util is not None and util >= busy_util_pct)
    if lock is None:
        return "rogue" if busy else "free"
    age = lock.get("age_hours")
    recent = age is not None and age * 60 < RECENT_LOCK_MIN
    return "claimed" if busy or recent else "idle_locked"


def _pick_lock(locks, gpu):
    mine = [lk for lk in locks if lk["gpu"] == gpu]
    if not mine:
        return None
    return min(mine, key=lambda lk: lk["age_hours"] if lk["age_hours"] is not None else 1e12)


def join_host(rows, locks, busy_mem_mib, busy_util_pct):
    gpus, counts = [], dict.fromkeys(STATES, 0)
    for row in rows[:MAX_GPUS]:
        lock = _pick_lock(locks, row["index"])
        state = classify(row, lock, busy_mem_mib, busy_util_pct)
        counts[state] += 1
        owner = None
        if lock is not None:
            owner = {k: lock[k] for k in OWNER_TEXT}
            age = lock["age_hours"]
            owner["age_hours"] = round(age, 1) if age is not None else None
        gpus.append({**row, "state": state, "owner": owner})
    return gpus, counts


# ---------- configuration ------------------------------------------------------

def config_path(flag=None, env=None):
    env = os.environ if env is None else env
    if flag and str(flag).strip():
        return Path(str(flag).strip()).expanduser()
    if hook := env.get("MUSEHIVE_GPU_CONFIG", "").strip():
        return Path(hook).expanduser()
    base = env.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / "swarm-hive" / "gpus.json"


def _check_keys(obj, allowed, where):
    for k in obj:
        if not (isinstance(k, str) and (k in allowed or k.startswith("_"))):
            raise ConfigError(f"{where} has an unknown key")


def validate_config(data):
    """Parsed JSON → normalized config, or ConfigError naming the field."""
    if not isinstance(data, dict) or data.get("version") != VERSION \
            or isinstance(data.get("version"), bool):
        raise ConfigError(f"config must be a JSON object with version {VERSION}")
    _check_keys(data, TOP_KEYS, "config")
    mem = data.get("busy_mem_mib", DEFAULT_MEM_MIB)
    if _number(mem) is None or mem < 0:
        raise ConfigError("busy_mem_mib must be a number >= 0")
    util = data.get("busy_util_pct", DEFAULT_UTIL_PCT)
    if _number(util) is None or not 0 <= util <= 100:
        raise ConfigError("busy_util_pct must be a number in [0, 100]")
    hosts = data.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        raise ConfigError("hosts must be a non-empty list")
    if len(hosts) > MAX_HOSTS:
        raise ConfigError(f"at most {MAX_HOSTS} hosts are supported")
    out, seen = [], set()
    for i, h in enumerate(hosts):
        where = f"hosts[{i}]"
        if not isinstance(h, dict):
            raise ConfigError(f"{where} must be an object")
        _check_keys(h, HOST_KEYS, where)
        hid = h.get("id")
        if not isinstance(hid, str) or not ID_RE.fullmatch(hid):
            raise ConfigError(f"{where}.id must be a lowercase slug")
        if hid in seen:
            raise ConfigError(f"{where}.id is a duplicate")
        seen.add(hid)
        transport = h.get("transport")
        if transport not in TRANSPORTS:
            raise ConfigError(f"{where}.transport must be one of {', '.join(TRANSPORTS)}")
        label = h.get("label", hid)
        if not isinstance(label, str) or not clean_text(label, 40):
            raise ConfigError(f"{where}.label must be a non-empty string")
        ssh_host = h.get("ssh_host")
        if transport != "local":
            if not isinstance(ssh_host, str) or not SSH_HOST_RE.fullmatch(ssh_host) \
                    or ssh_host.startswith("-") or len(ssh_host) > 128:
                raise ConfigError(f"{where}.ssh_host is missing or invalid")
        elif ssh_host is not None:
            raise ConfigError(f"{where}.ssh_host is only valid for ssh transports")
        reg = h.get("registry_dir")
        if reg is not None:
            if not isinstance(reg, str) or not reg.strip() or len(reg) > 256 \
                    or any(c in BAD_DIR_CHARS or unicodedata.category(c) == "Cc" for c in reg):
                raise ConfigError(f"{where}.registry_dir is invalid")
        tmo = h.get("timeout_s", DEFAULT_TIMEOUT)
        if _number(tmo) is None or not TIMEOUT_RANGE[0] <= tmo <= TIMEOUT_RANGE[1]:
            raise ConfigError(f"{where}.timeout_s must be a number in "
                              f"[{TIMEOUT_RANGE[0]}, {TIMEOUT_RANGE[1]}]")
        out.append({"id": hid, "label": clean_text(label, 40), "transport": transport,
                    "ssh_host": ssh_host if transport != "local" else None,
                    "registry_dir": reg, "timeout_s": int(tmo)})
    return {"busy_mem_mib": mem, "busy_util_pct": util, "hosts": out}


def load_config(path):
    """None when the file does not exist; ConfigError when unreadable or bad."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        raise ConfigError("config file is unreadable") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ConfigError("config file is not valid JSON") from None
    return validate_config(data)


# ---------- transports ---------------------------------------------------------

def run_argv(argv, timeout):
    """Run argv without a shell; a non-zero exit raises HostError by its code."""
    try:
        proc = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=timeout)
    except FileNotFoundError:
        raise HostError("nvidia_smi_missing" if argv[0] == "nvidia-smi"
                        else "transport_error") from None
    except subprocess.TimeoutExpired:
        raise HostError("timeout") from None
    except OSError:
        raise HostError("transport_error") from None
    return proc.returncode, proc.stdout


def ssh_argv(host, remote_cmd):
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={host['timeout_s']}",
            "-T", host["ssh_host"], remote_cmd]


def posix_dir(d):
    """A directory word for a POSIX remote shell: quoted, keeping a leading ~/."""
    d = d.rstrip("/") or "/"
    if d == "~":
        return "~"
    return "~/" + shlex.quote(d[2:]) if d.startswith("~/") else shlex.quote(d)


def linux_remote_cmd(registry_dir):
    nv = shlex.join(["nvidia-smi", *NVSMI_ARGS])
    cmd = f"{nv}; rc=$?; echo {REG_MARK}"
    if registry_dir:
        cmd += (f"; cat -- {posix_dir(registry_dir)}/gpu*.json"
                f" 2>/dev/null | head -c {MAX_REG_BYTES}")
    return cmd + "; exit $rc"


def windows_script(registry_dir):
    lines = [
        "$ErrorActionPreference = 'SilentlyContinue'",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "& nvidia-smi " + " ".join(NVSMI_ARGS),
        "$rc = $LASTEXITCODE",
        f"Write-Output '{REG_MARK}'",
    ]
    if registry_dir:
        lines += [
            "$d = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String("
            f"'{base64.b64encode(registry_dir.encode('utf-8')).decode()}'))",
            "if (Test-Path -LiteralPath $d -PathType Container) {",
            "  Get-ChildItem -LiteralPath $d -Filter 'gpu*.json' -File |"
            f" Sort-Object Name | Select-Object -First {MAX_LOCK_FILES} |",
            "  ForEach-Object { Get-Content -LiteralPath $_.FullName -Raw -Encoding UTF8; '' }",
            "}",
        ]
    lines.append("if ($null -eq $rc) { $rc = 127 }; exit $rc")
    return "\n".join(lines)


def windows_remote_cmd(registry_dir):
    encoded = base64.b64encode(windows_script(registry_dir).encode("utf-16-le")).decode()
    return f"powershell -NoProfile -NonInteractive -EncodedCommand {encoded}"


def read_local_registry(registry_dir):
    if not registry_dir:
        return ""
    root = Path(registry_dir).expanduser()
    if not root.is_dir():
        return ""
    chunks, total = [], 0
    for f in sorted(root.glob("gpu*.json"))[:MAX_LOCK_FILES]:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                text = fh.read(MAX_REG_BYTES)
        except OSError:
            continue
        chunks.append(text)
        total += len(text)
        if total >= MAX_REG_BYTES:
            break
    return "\n".join(chunks)


def split_marked(out):
    nv, _, reg = str(out or "").partition(REG_MARK)
    return nv, reg


def query_host(host, run=run_argv, now=None):
    """(rows, registry text) for one host; HostError on failure."""
    timeout = host["timeout_s"] + PROC_GRACE_S
    if host["transport"] == "local":
        rc, out = run(["nvidia-smi", *NVSMI_ARGS], timeout)
        if rc != 0:
            raise HostError("nvidia_smi_failed")
        nv, reg = out, read_local_registry(host["registry_dir"])
    else:
        cmd = (linux_remote_cmd if host["transport"] == "ssh_linux"
               else windows_remote_cmd)(host["registry_dir"])
        rc, out = run(ssh_argv(host, cmd), timeout)
        if rc == 255:
            raise HostError("ssh_unreachable")
        if rc == 127:
            raise HostError("nvidia_smi_missing")
        if rc != 0:
            raise HostError("nvidia_smi_failed")
        nv, reg = split_marked(out)
    rows = parse_nvidia_smi(nv)
    if not rows:
        raise HostError("no_gpus")
    return rows, parse_registry(reg, now)


def host_payload(host, cfg, run=run_argv, now=None):
    base = {"id": host["id"], "label": host["label"], "transport": host["transport"]}
    try:
        rows, locks = query_host(host, run, now)
    except HostError as e:
        return {**base, "status": "error", "reason": e.code, "gpus": [],
                "counts": dict.fromkeys(STATES, 0)}
    gpus, counts = join_host(rows, locks, cfg["busy_mem_mib"], cfg["busy_util_pct"])
    return {**base, "status": "ok", "gpus": gpus, "counts": counts}


def scrub(payload, secrets):
    """Belt and braces: replace any configured alias or directory that slipped
    into a string (e.g. via a lock's project field) before anything is printed.
    Only free-text display fields are touched; ids, states and codes never are."""
    def text(v):
        if not isinstance(v, str):
            return v
        for s in secrets:
            v = v.replace(s, "…")
        return v
    for h in payload["hosts"]:
        h["label"] = text(h["label"])
        for g in h["gpus"]:
            g["name"] = text(g["name"])
            for k in OWNER_TEXT:
                if g["owner"] and k in g["owner"]:
                    g["owner"][k] = text(g["owner"][k])
    return payload


def collect(cfg, run=run_argv, now=None):
    hosts = cfg["hosts"]
    with ThreadPoolExecutor(max_workers=max(1, len(hosts))) as pool:
        results = list(pool.map(lambda h: host_payload(h, cfg, run, now), hosts))
    ok = sum(1 for h in results if h["status"] == "ok")
    status = "ok" if ok == len(results) else ("partial" if ok else "error")
    secrets = sorted({s for h in hosts for s in (h["ssh_host"], h["registry_dir"])
                      if s and len(s) >= 3}, key=len, reverse=True)
    payload = {"status": status, "configured": True, "source": "config",
               "thresholds": {"busy_mem_mib": cfg["busy_mem_mib"],
                              "busy_util_pct": cfg["busy_util_pct"]},
               "hosts": results}
    return scrub(payload, secrets)


def demo_payload():
    gpus, counts = join_host([dict(r) for r in DEMO_ROWS],
                             [{**lk, "started_unix": None} for lk in DEMO_LOCKS],
                             DEMO_CONFIG["busy_mem_mib"], DEMO_CONFIG["busy_util_pct"])
    return {"status": "ok", "configured": True, "source": "demo",
            "thresholds": dict(DEMO_CONFIG),
            "hosts": [{**DEMO_HOST, "transport": "local", "status": "ok",
                       "gpus": gpus, "counts": counts}]}


# ---------- command line -------------------------------------------------------

def _fmt_gb(mib):
    return "?" if mib is None else f"{mib / 1024:.1f}"


def print_table(payload, out):
    for h in payload["hosts"]:
        if h["status"] != "ok":
            print(f"{h['label']}: error ({h['reason']})", file=out)
            continue
        summary = " · ".join(f"{n} {s}" for s, n in h["counts"].items() if n)
        print(f"{h['label']}: {summary}", file=out)
        for g in h["gpus"]:
            util = "?" if g["util_pct"] is None else f"{g['util_pct']}%"
            owner = g["owner"] or {}
            who = " / ".join(x for x in (owner.get("project"), owner.get("name")) if x)
            print(f"  GPU {g['index']} {g['name']}  {_fmt_gb(g['mem_used_mib'])}"
                  f"/{_fmt_gb(g['mem_total_mib'])} GB  {util:>4}  {g['state']}"
                  + (f"  {who}" if who else ""), file=out)


def build_parser():
    parser = argparse.ArgumentParser(
        description="Read-only GPU status: nvidia-smi joined with gpu-registry locks.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_list = sub.add_parser("list", help="show GPU status per host (read-only)")
    p_list.add_argument("--config", help="config file (overrides MUSEHIVE_GPU_CONFIG)")
    p_list.add_argument("--hive-json", action="store_true",
                        help="print the hive GPU payload as JSON")
    p_list.add_argument("--demo", action="store_true",
                        help="print the built-in public demo host without reading config")
    return parser


def main(argv=None, run=run_argv, env=None, out=None, err=None, now=None):
    out, err = out or sys.stdout, err or sys.stderr
    args = build_parser().parse_args(argv)
    observed = now_iso()
    if args.demo:
        payload = demo_payload()
    else:
        try:
            cfg = load_config(config_path(args.config, env))
        except ConfigError as e:
            if not args.hive_json:
                print(f"gpu_status: {e}", file=err)
                return 2
            print(json.dumps({"status": "error", "configured": True, "hosts": [],
                              "reason": "config_invalid", "detail": str(e),
                              "observed_at": observed}), file=out)
            return 0
        if cfg is None:
            if not args.hive_json:
                print("gpu_status: not configured (pass --config, set "
                      "MUSEHIVE_GPU_CONFIG or write swarm-hive/gpus.json)", file=out)
                return 0
            print(json.dumps({"status": "unavailable", "configured": False,
                              "hosts": [], "observed_at": observed}), file=out)
            return 0
        payload = collect(cfg, run, now)
    if args.hive_json:
        print(json.dumps({**payload, "observed_at": observed}, ensure_ascii=False), file=out)
    else:
        print_table(payload, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
