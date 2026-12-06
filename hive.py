"""The live hive behind /api/hive: one process, two speeds, zero daemons.

Every source owns a TTL and a single-flight lock and refreshes only when a request
arrives after the TTL expired — there is no background timer, so closed or hidden
tabs mean zero upstream calls. Fast local reads (processes, gate, sessions, fleet)
run in `fast_pool`; slow skill panels (quota, config, plugins) run in `slow_pool`
and report "collecting" until they land, so a 30 s panel never starves the page.

Everything emitted is strictly allowlisted: no raw argv, prompts, paths or
backend handles. Sources are shown separately (herdr pane / local process /
session record); a session and a pane merge only when both explicitly carry the
same correlation key and the record is still fresh. On failure the last good
value stays, stamped with its own original observed_at plus a stale note.
"""
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import swarm

VERSION = "hive/1"
COLD_WAIT = 0.8          # the first cold request may wait this long for fast lanes
FORCE_MIN_S = 5.0        # ?force=1 may re-trigger one source at most this often
FAST_TTL = 2.5           # local processes & gate, herdr panes, session records
QUOTA_TTL = 90.0         # vendor fuel bars
SLOW_TTL = 60.0          # config + plugin discovery
BOARD_TTL = 25.0         # queen board fold: upstream ≤5 s + 25 s TTL ≪ 40 s to paint
FLEET_TIMEOUT = 2.5
PLUGIN_TIMEOUT, QUOTA_TIMEOUT, CONFIG_TIMEOUT = 20.0, 25.0, 15.0
BOARD_TIMEOUT = 20.0
FAST_TIMEOUT = 5.0
MAX_TASKS = 64
NOTE_TASKS_EMPTY, NOTE_TASKS_ERROR = "暂无任务", "状态暂不可用"
ROLE_LABELS = {"queen": "蜂后", "worker": "工蜂", "guard": "守卫蜂", "scout": "侦察蜂"}
MAX_TITLE, MAX_LABEL = 80, 80
MAX_PLUGINS = 24
MAX_BOARDS, MAX_BOARD_BLOCKS, MAX_BOARD_NEEDS = 16, 64, 32
CLIS = ("claude", "codex", "devin", "agy")
INTERPRETERS = {"node", "nodejs", "bun", "deno", "python", "python3"}
CODEX_VALUE_FLAGS = {"-p", "--profile", "-m", "--model", "-s", "--sandbox", "-c",
                     "--config", "-C", "--cd", "--cwd", "--add-dir", "-o",
                     "--output-last-message", "-a", "--ask-for-approval"}
NEED_RE = re.compile(r"\b(?:needs-you|need|question|ask)\b|等[你候拍板]", re.I)
HOME_PATH_RE = re.compile(r"(?:/home|/Users)/[^/\s]+")
PLUGIN_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
BUILTIN_PANELS = {"swarm-config", "swarm-quota"}
SESSION_FRESH_S = 3600       # a record this old still counts as a fresh bee
MERGE_FRESH_S = SESSION_FRESH_S  # older than this, records never merge into panes
LOAD_FACTOR_DEFAULT, IO_MAX_DEFAULT = 1.0, 30.0
ACTIVE_BOARD_STATES = {"claimed", "working", "delivered", "blocked",
                     "technical-verification"}
NOTE_SNAPSHOT = ("Read-only snapshot, not a live heartbeat. Launched does not mean working; "
                 "roles and models appear only when reported by the source.")
NOTE_EMPTY = "No session records found. Start a my-rules session, then refresh."
NOTE_ERROR = ("Cannot read session source. Check its JSON format and permissions; "
              "no demo data has been substituted.")
NOTE_BOARD_UNCONFIGURED = ("看板未接入（未配置 ~/.config/swarm-hive/boards "
                         "或 SWARM_HIVE_BOARDS）")
NOTE_BOARD_UNREACHABLE = "看板不可达（保留上次结果或请检查 gh/网络）"
NOTE_BOARD_UNAVAILABLE = "看板未接入（找不到 board_fold.py）"
NOTE_BOARD_PARTIAL = "部分看板不可达"
NOTE_BOARD_COLLECTING = "看板采集中"
NOTE_QUEEN_AWAY = "蜂后会话未在本机运行或已离开"
PID_REUSE_GRACE_S = 5.0     # a proc may start at most this long after the check-in


class Unavailable(Exception):
    """A source that is cleanly not connected (tool or skill missing)."""


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def one_line(text, limit=MAX_TITLE):
    t = " ".join(str(text or "").split())
    return t[:limit - 1] + "…" if len(t) > limit else t


def scrub_home(text):
    """Collapse /home/<user> and /Users/<user> prefixes to ~ so personal home
    paths that ride inside pane titles or labels never reach the UI."""
    return HOME_PATH_RE.sub("~", str(text or ""))


def age_seconds(iso_text, now=None):
    """Seconds since an ISO timestamp; None when it is missing or unparseable."""
    if not isinstance(iso_text, str) or not iso_text.strip():
        return None
    try:
        d = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()          # naive stamps are treated as local time
    return ((now or datetime.now().astimezone()) - d).total_seconds()


def iso_epoch(iso_text):
    """UTC epoch seconds for an ISO stamp; None when missing or unparseable."""
    if not isinstance(iso_text, str) or not iso_text.strip():
        return None
    try:
        d = datetime.fromisoformat(iso_text)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.astimezone()          # naive stamps are treated as local time
    return d.timestamp()


def positive(value, default):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    return v if 0 < v < 1e3 else default


def _int_or_none(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def http_url(value):
    """A click-safe link: only absolute http(s) without embedded credentials passes."""
    v = str(value or "").strip()
    if not v.startswith(("https://", "http://")):
        return None
    try:
        u = urlsplit(v)
    except ValueError:
        return None
    if not u.hostname or u.username is not None or u.password is not None or "@" in u.netloc:
        return None
    return v


def worker_label(worker):
    """'kind/model name' from a board worker record; None when nothing is reported."""
    if not isinstance(worker, dict):
        return None
    who = "/".join(x for x in (worker.get("kind"), worker.get("model"))
                   if isinstance(x, str) and x)
    name = worker.get("name")
    if isinstance(name, str) and name:
        who = (who + " " + name).strip()
    return one_line(scrub_home(who), 60) or None


# ---------- source collectors ------------------------------------------------

def program_index(argv):
    """Index of the program word: argv[0], or the script after an interpreter's options."""
    if not argv or Path(argv[0]).name not in INTERPRETERS:
        return 0
    i = 1
    while i < len(argv) and argv[i].startswith("-"):
        i += 1
    return i if i < len(argv) else 0


def proc_bee(pid, argv, observed, started_at=None):
    """An allowlisted bee for a supported agent CLI, or None. Never emits argv text."""
    if not argv:
        return None
    i = program_index(argv)
    name = Path(argv[i]).name if i < len(argv) else ""
    if name not in CLIS:
        return None
    rest = argv[i + 1:]
    if name == "codex":
        headless, skip = False, False
        for w in rest:                      # exec is the first real positional word
            if skip:
                skip = False
            elif w.startswith("-"):
                skip = w in CODEX_VALUE_FLAGS
            else:
                headless = w == "exec"
                break
    else:
        headless = "-p" in rest or "--print" in rest
    bee = {"id": f"proc-{name}-{pid}", "name": f"{name} #{pid}", "kind": name,
           "pid": pid, "mode": "headless" if headless else "interactive",
           "status": "working", "zone": "working", "fresh": True,
           "source": "local_proc", "observed_at": observed}
    if started_at is not None:
        bee["started_at"] = started_at    # internal only: stripped before /api/hive
    return bee


def _proc_clock(proc_dir):
    """(boot epoch, clock ticks per second) for /proc start-time math, or None."""
    try:
        for line in (proc_dir / "stat").read_text().splitlines():
            if line.startswith("btime "):
                return int(line.split()[1]), os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError):
        pass
    return None


def _proc_start(pid_dir, clock):
    """A process's start as a UTC epoch float: btime + starttime/clk_tck.
    Field 22 is counted after the LAST ')' so a comm with spaces or parens can
    never shift the index; None whenever any piece is unreadable."""
    if clock is None:
        return None
    try:
        stat = (pid_dir / "stat").read_text()
        ticks = int(stat[stat.rindex(")") + 2:].split()[19])
        return clock[0] + ticks / clock[1]
    except (OSError, ValueError, IndexError):
        return None


def _lstart_epoch(text):
    """`ps lstart` ctime text -> local-time epoch float; None when unparseable."""
    if not isinstance(text, str):
        return None
    try:
        return time.mktime(time.strptime(text.strip(), "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def scan_procs(ctx):
    """Allowlisted agent-CLI bees from /proc (Linux) or `ps` (other POSIX).
    Each bee carries its pid and, when readable, the process start epoch —
    board queen check-ins need both for the anti-PID-reuse match."""
    proc_dir = Path(ctx.get("proc_dir") or "/proc")
    observed = now_iso()
    me = str(os.getpid())
    bees = []
    if proc_dir.is_dir():
        clock = _proc_clock(proc_dir)
        with suppress(OSError):
            for entry in proc_dir.iterdir():
                if not entry.name.isdigit() or entry.name == me:
                    continue
                try:
                    raw = (entry / "cmdline").read_bytes()
                except OSError:
                    continue
                argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
                bee = proc_bee(int(entry.name), argv, observed,
                               _proc_start(entry, clock))
                if bee:
                    bees.append(bee)
        return bees
    if str(proc_dir) != "/proc":        # an explicit scan dir that vanished is empty
        return bees
    try:
        out = ctx["run"](["env", "LC_ALL=C", "ps", "-eo", "pid=,lstart=,args="],
                         timeout=FLEET_TIMEOUT)
    except (OSError, subprocess.SubprocessError, RuntimeError):
        return bees
    for line in out.splitlines():
        parts = line.strip().split(None, 6)
        if len(parts) < 7 or not parts[0].isdigit() or parts[0] == me:
            continue
        started = _lstart_epoch(" ".join(parts[1:6]))
        with suppress(ValueError):
            bee = proc_bee(int(parts[0]), shlex.split(parts[6]), observed, started)
            if bee:
                bees.append(bee)
    return bees


def machine_swarm(ctx):
    """The [swarm] table of machine.toml (what gate.sh reads); {} when absent."""
    try:
        with open(ctx["machine_toml"], "rb") as fh:
            sw = tomllib.load(fh).get("swarm", {})
        return sw if isinstance(sw, dict) else {}
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def gate_reading(ctx):
    """The dispatch-gate reading computed with gate.sh's own rules, stdlib only:
    load ≤ load_factor × cores and io full avg10 < io_max; io is skipped only when
    /proc/pressure/io is absent, and an unreadable file waits instead of failing open."""
    sw = machine_swarm(ctx)
    factor = positive(sw.get("load_factor"), LOAD_FACTOR_DEFAULT)
    io_max = positive(sw.get("io_full_max"), IO_MAX_DEFAULT)
    try:
        load = float(ctx["load"]) if ctx.get("load") is not None else os.getloadavg()[0]
    except (OSError, TypeError, ValueError):
        load = None
    try:
        cores = int(ctx["cores"]) if ctx.get("cores") else len(os.sched_getaffinity(0))
    except (OSError, TypeError, ValueError):
        cores = os.cpu_count() or 1
    limit = factor * cores
    io_path = ctx.get("io_path") or "/proc/pressure/io"
    try:
        text = Path(io_path).read_text(encoding="utf-8")
        io = float(text.split("full avg10=")[1].split()[0])
        io_state = "ok"
    except FileNotFoundError:
        io, io_state = None, "n/a"
    except (OSError, IndexError, ValueError):
        io, io_state = None, "unreadable"
    load_ok = load is not None and load <= limit
    io_ok = io_state in ("n/a",) or (io_state == "ok" and io < io_max)
    if io_state == "unreadable":
        io_ok = False
    verdict = "ok" if load_ok and io_ok else "wait"
    reason = None
    if verdict == "wait":
        why = []
        if load is None:
            why.append("load unreadable")
        elif not load_ok:
            why.append(f"load {load:.1f} 超过上限 {limit:g}")
        if not io_ok:
            why.append("io pressure unreadable" if io_state == "unreadable"
                       else f"io full avg10 {io:g} ≥ {io_max:g}")
        reason = "；".join(why)
    return {"load": load, "cores": cores, "load_factor": factor, "limit": limit,
            "io_avg10": io, "io_state": io_state, "io_max": io_max,
            "verdict": verdict, "reason": reason,
            "source": "本机读数（queen gate 同规则）", "observed_at": now_iso()}


def collect_local(ctx):
    """Fast source: allowlisted process bees plus the gate reading. No dependencies."""
    return {"status": "ok", "bees": scan_procs(ctx), "gate": gate_reading(ctx)}


def fleet_row(row, wlabels):
    """One herdr pane → (allowlisted bee, needs_you entry or None).

    needs_you fires on class needs-you OR status blocked OR any raw label key/value
    matching the need pattern — including labels a 'working' status would mask."""
    labels_raw = row.get("labels") if isinstance(row.get("labels"), dict) else {}
    labels = {one_line(scrub_home(k), 40): one_line(scrub_home(v), MAX_LABEL)
              for k, v in labels_raw.items() if isinstance(k, str)}
    hits = [f"{k}: {labels_raw[k]}" for k in labels_raw
            if NEED_RE.search(str(k)) or NEED_RE.search(str(labels_raw[k]))]
    cls = str(row.get("class") or "")
    status = str(row.get("status") or "unknown")
    reasons = []
    if status == "blocked":
        reasons.append("herdr 状态 blocked")
    if cls == "needs-you":
        reasons.append("类别 needs-you")
    reasons += [f"标签 {one_line(scrub_home(h), 60)}" for h in hits]
    pane = str(row.get("pane") or "")
    ws = str(row.get("workspace") or "")
    zone = "attention" if reasons or cls == "waiting" or status == "waiting" \
        else "working" if status == "working" else "resting"
    bee = {"id": f"pane-{pane}", "name": one_line(row.get("agent") or pane or "agent", 40),
           "kind": str(row.get("agent") or "agent"), "pane": pane,
           "workspace": ws, "workspace_label": one_line(wlabels.get(ws) or ws, 40),
           "title": one_line(scrub_home(row.get("title"))), "class": cls, "labels": labels,
           "status": status, "zone": zone, "fresh": True, "source": "fleet",
           "observed_at": now_iso()}
    session = row.get("session")
    if isinstance(session, str) and session.strip():
        bee["corr"] = {"pane": pane, "session": session}
        if _int_or_none(row.get("generation")) is not None:
            bee["corr"]["generation"] = row["generation"]
    need = None
    if reasons:
        need = {"id": f"need-{pane}", "source": "fleet", "reason": "；".join(reasons),
                "pane": pane, "workspace": ws, "workspace_label": bee["workspace_label"],
                "agent": bee["kind"], "title": bee["title"], "observed_at": bee["observed_at"]}
    return bee, need


def collect_fleet(ctx):
    """Fast source: herdr panes via `my-rules fleet --json` (optional integration)."""
    if ctx["which"]("my-rules") is None:
        raise Unavailable("herdr / my-rules 未接入")
    try:
        out = ctx["run"](["my-rules", "fleet", "--json"], timeout=FLEET_TIMEOUT)
        data = json.loads(out)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        raise Unavailable("herdr / my-rules 未接入") from None
    wlabels = {w["workspace"]: w.get("label") or w["workspace"]
               for w in data.get("workspaces") or [] if isinstance(w, dict) and w.get("workspace")}
    bees, needs = [], []
    for row in data.get("agents") or []:
        if not isinstance(row, dict):
            continue
        bee, need = fleet_row(row, wlabels)
        bees.append(bee)
        if need:
            needs.append(need)
    return {"status": "ok", "bees": bees, "needs_you": needs}


def collect_sessions(ctx):
    """Fast source: recorded sessions as their own clearly labeled bees."""
    try:
        records, mode = swarm.session_records(ctx.get("roster"))
        bees = []
        for r in records:
            m = swarm.member(r)
            age = age_seconds(m["updated_at"])
            fresh = age is not None and age < SESSION_FRESH_S
            status = m["status"]
            zone = "working" if status == "working" and fresh else \
                "attention" if status == "waiting" and fresh else "resting"
            bee = {"id": f"session-{m['name']}", "name": m["name"], "kind": m["kind"],
                   "role": m["role"], "model": m["model"], "status": status,
                   "zone": zone, "fresh": fresh, "source": "session",
                   "observed_at": m["updated_at"] or None}
            corr = {k: r[k] for k in ("pane", "session_token", "token", "claim_token")
                    if isinstance(r.get(k), str) and r[k].strip()}
            if _int_or_none(r.get("generation")) is not None:
                corr["generation"] = r["generation"]
            if corr:
                bee["corr"] = corr
            bees.append(bee)
        note = NOTE_SNAPSHOT if bees or mode == "snapshot" else NOTE_EMPTY
        return {"status": "ok", "mode": mode, "note": note, "bees": bees}
    except (OSError, ValueError, UnicodeError):
        return {"status": "ok", "mode": "error", "note": NOTE_ERROR, "bees": []}


def run_hive(ctx, only, timeout):
    """One `hive.py --only <ids> --json` call → the list of hive-1 panel payloads."""
    out = ctx["run"]([sys.executable, str(ctx["hive_script"]),
                      "--only", only, "--json", "--timeout", str(int(timeout))],
                     timeout=timeout + 10)
    arr = json.loads(out)
    if not isinstance(arr, list):
        raise ValueError("hive.py output is not a JSON list")
    return arr


def collect_quota(ctx):
    """Slow source: vendor fuel bars via the swarm-quota hive panel (optional)."""
    qs = ctx.get("quota_script")
    if not qs and not ctx.get("hive_script"):
        raise Unavailable("swarm-quota 未接入")
    try:
        if qs:  # built-in collector, direct call
            one = json.loads(ctx["run"]([sys.executable, str(qs), "--hive-json"],
                                        timeout=QUOTA_TIMEOUT + 10))
            arr = [one] if isinstance(one, dict) else None
            if arr is None:
                raise ValueError("quota.py output is not a JSON object")
        else:  # legacy swarm-hive wrapper
            arr = run_hive(ctx, "swarm-quota", QUOTA_TIMEOUT)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
        raise Unavailable(f"swarm-quota 未接入（{type(e).__name__}）") from None
    panel = next((p for p in arr if isinstance(p, dict) and p.get("panel") == "swarm-quota"), None)
    if panel is None:
        raise Unavailable("swarm-quota 未接入")
    vendors = []
    for sec in panel.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        windows = []
        for row in sec.get("rows") or []:
            cells = (list(row) + [None] * 4)[:4] if isinstance(row, list) else [None] * 4
            name, remaining, reset, observed = (str(c) if c is not None else "" for c in cells)
            m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*%", remaining)
            windows.append({"name": name, "remaining_text": remaining,
                            "pct": float(m.group(1)) if m else None,
                            "reset_at": reset, "observed_at": observed})
        note = sec.get("note")
        vendors.append({"vendor": str(sec.get("heading") or "?"), "windows": windows,
                        "status": "unavailable" if note else "ok",
                        "note": one_line(note, 120) if isinstance(note, str) else None})
    return {"status": str(panel.get("status") or "unknown"),
            "reason": panel.get("reason") if isinstance(panel.get("reason"), str) else None,
            "observed_at": panel.get("observed_at"), "vendors": vendors}


def collect_config(ctx):
    """Slow source: only allowlisted sections of swarm-config — lineup defaults and
    merge/review classes. Board quotes and process snippets are never forwarded."""
    if not ctx.get("hive_script"):
        raise Unavailable("swarm-config 未接入")
    try:
        arr = run_hive(ctx, "swarm-config", CONFIG_TIMEOUT)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
        raise Unavailable(f"swarm-config 未接入（{type(e).__name__}）") from None
    panel = next((p for p in arr if isinstance(p, dict) and p.get("panel") == "swarm-config"), None)
    if panel is None:
        raise Unavailable("swarm-config 未接入")
    keep = ("阵容 · 本机默认", "合并规则")
    sections = []
    for sec in panel.get("sections") or []:
        if not isinstance(sec, dict) or not str(sec.get("heading") or "").startswith(keep):
            continue
        cols = [one_line(c, 40) for c in sec.get("columns") or []]
        rows = [[one_line(c, 120) if c is not None else "" for c in list(r)[:len(cols)]]
                for r in sec.get("rows") or [] if isinstance(r, list)]
        item = {"heading": one_line(sec.get("heading"), 60), "columns": cols, "rows": rows}
        if isinstance(sec.get("note"), str):
            item["note"] = one_line(sec["note"], 160)
        sections.append(item)
    return {"status": str(panel.get("status") or "unknown"),
            "observed_at": panel.get("observed_at"), "sections": sections}


def discover_plugins(script):
    """hive-1 plugins beside the swarm-hive skill, minus the two built-in panels."""
    root = Path(script).resolve().parent.parent.parent
    found = []
    if not root.is_dir():
        return found
    for child in sorted(root.iterdir()):
        manifest = child / "skill.toml"
        if not child.is_dir() or not manifest.is_file():
            continue
        try:
            data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
        hv = data.get("hive")
        if not isinstance(hv, dict):
            continue
        pid = data.get("id") if isinstance(data.get("id"), str) else child.name
        if pid in BUILTIN_PANELS or not PLUGIN_ID_RE.fullmatch(pid):
            continue
        found.append({"id": pid,
                      "title": one_line(hv.get("title") or pid, 60)})
        if len(found) >= MAX_PLUGINS:
            break
    return found


def collect_plugins(ctx):
    """Slow source: summary cards for unknown hive-1 plugins (detail stays manual)."""
    script = ctx.get("hive_script")
    if not script:
        raise Unavailable("swarm-hive 未接入")
    discovered = discover_plugins(script)
    if not discovered:
        return {"status": "ok", "plugins": []}
    try:
        arr = run_hive(ctx, ",".join(p["id"] for p in discovered), PLUGIN_TIMEOUT)
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError) as e:
        raise Unavailable(f"插件读取失败（{type(e).__name__}）") from None
    titles = {p["id"]: p["title"] for p in discovered}
    plugins = []
    for pid in titles:
        panel = next((p for p in arr if isinstance(p, dict) and p.get("panel") == pid), {})
        plugins.append({"id": pid, "title": str(panel.get("title") or titles[pid]),
                        "status": str(panel.get("status") or "unknown"),
                        "observed_at": panel.get("observed_at"),
                        "section_count": len(panel.get("sections") or [])})
    return {"status": "ok", "plugins": plugins}


# ---------- queen boards ------------------------------------------------------

BUILTIN_BOARD_FOLD = Path(__file__).resolve().parent / "scripts" / "board_fold.py"
BUILTIN_QUOTA = Path(__file__).resolve().parent / "scripts" / "quota.py"


def find_quota_script(env=None):
    """Built-in quota collector: MUSEHIVE_QUOTA_SCRIPT wins, else scripts/quota.py."""
    env = os.environ if env is None else env
    if hook := env.get("MUSEHIVE_QUOTA_SCRIPT", "").strip():
        if (p := Path(hook).expanduser()).is_file():
            return p
    return BUILTIN_QUOTA if BUILTIN_QUOTA.is_file() else None


def board_fold_script(ctx):
    """Where board_fold.py lives: the ctx hook first (tests/default_ctx), then the
    env override, then beside the swarm-hive hive.py. An explicit-but-missing hook
    answers None instead of falling through to the sibling guess."""
    cand = ctx.get("board_fold_script")
    if cand is not None:
        p = Path(str(cand)).expanduser()
        return p if str(cand).strip() and p.is_file() else None
    hook = os.environ.get("MUSEHIVE_BOARD_FOLD_SCRIPT", "").strip()
    if hook:
        p = Path(hook).expanduser()
        return p if p.is_file() else None
    hs = ctx.get("hive_script")
    if hs:
        p = Path(hs).parent / "board_fold.py"
        if p.is_file():
            return p
    if (p := BUILTIN_BOARD_FOLD).is_file():
        return p
    return None


def find_board_fold_script(env=None, hive_script=None):
    """Discovery for default_ctx: MUSEHIVE_BOARD_FOLD_SCRIPT wins, else the sibling
    of the resolved swarm-hive hive.py, else the built-in scripts/board_fold.py."""
    env = os.environ if env is None else env
    if hook := env.get("MUSEHIVE_BOARD_FOLD_SCRIPT", "").strip():
        p = Path(hook).expanduser()
        return p if p.is_file() else None
    hs = hive_script if hive_script is not None else find_hive_script(env)
    if hs:
        p = Path(hs).parent / "board_fold.py"
        if p.is_file():
            return p
    if BUILTIN_BOARD_FOLD.is_file():
        return BUILTIN_BOARD_FOLD
    return None


def clean_board(b):
    """One allowlisted board for /api/hive: summary plus block-pill fields only —
    event streams, quoted bodies and raw worker dicts never reach the page."""
    blocks = []
    for blk in (b.get("blocks") or [])[:MAX_BOARD_BLOCKS]:
        if not isinstance(blk, dict):
            continue
        worker = blk.get("worker") if isinstance(blk.get("worker"), dict) else {}
        blocks.append({
            "key": one_line(blk.get("key"), 24),
            "title": one_line(scrub_home(blk.get("title"))),
            "state": one_line(blk.get("state"), 32),
            "generation": _int_or_none(blk.get("generation")),
            "worker_label": worker_label(worker),
            "deliverable_url": http_url(blk.get("deliverable_url")),
            "comment_url": http_url(blk.get("comment_url")),
            "blocked_reason": one_line(scrub_home(blk.get("blocked_reason")), 160) or None,
            "blocked_gate": one_line(blk.get("blocked_gate"), 40) or None,
            "updated_at": blk.get("updated_at")
            if isinstance(blk.get("updated_at"), str) else None})
    summary = {str(k): v for k, v in (b.get("summary") or {}).items()
               if _int_or_none(v) is not None and v >= 0}
    return {"board": one_line(b.get("board"), 80), "url": http_url(b.get("url")),
            "title": one_line(scrub_home(b.get("title"))),
            "status": str(b.get("status") or "error"),
            "reason": one_line(scrub_home(b.get("reason")), 160),
            "observed_at": b.get("observed_at")
            if isinstance(b.get("observed_at"), str) else None,
            "plan_id": one_line(b.get("plan_id"), 40),
            "summary": summary, "blocks": blocks}


def board_bees(board, observed):
    """Recorded worker bees for active blocks. A board 'working' is a logged event,
    never a live OS heartbeat: fresh stays False and animated stays off."""
    bees = []
    for blk in board.get("blocks") or []:
        if not isinstance(blk, dict):
            continue
        state = str(blk.get("state") or "")
        if state not in ACTIVE_BOARD_STATES:
            continue
        worker = blk.get("worker") if isinstance(blk.get("worker"), dict) else {}
        key = one_line(blk.get("key") or blk.get("request_id") or "?", 24)
        bee = {"id": f"board-{board['board']}#{key}",
               "name": one_line(scrub_home(worker.get("name") or blk.get("title")
                                           or f"{board['board']}#{key}"), 40),
               "kind": one_line(worker.get("kind") or "board", 24),
               "role": "worker",
               "status": state, "board_state": state,
               "zone": "attention" if state == "blocked" else "working",
               "fresh": False, "animated": False, "board_recorded": True,
               "source": "board", "board": board["board"], "block_key": key,
               "title": one_line(scrub_home(blk.get("title"))),
               "deliverable_url": http_url(blk.get("deliverable_url")),
               "comment_url": http_url(blk.get("comment_url")),
               "generation": _int_or_none(blk.get("generation")),
               "observed_at": blk.get("updated_at") or board.get("observed_at")
               or observed}
        model = worker.get("model")
        if isinstance(model, str) and model:
            bee["model"] = one_line(scrub_home(model), 60)
        bc = blk.get("corr") if isinstance(blk.get("corr"), dict) else {}
        corr = {k: bc[k] for k in ("claim_token", "session", "pane", "workspace")
                if isinstance(bc.get(k), str) and bc[k]}
        if _int_or_none(blk.get("generation")) is not None:
            corr["generation"] = blk["generation"]
        if isinstance(blk.get("claim_token"), str) and blk["claim_token"]:
            corr.setdefault("claim_token", blk["claim_token"])
        for wkey in ("session", "pane"):
            if isinstance(worker.get(wkey), str) and worker[wkey]:
                corr.setdefault(wkey, worker[wkey])
        if isinstance(blk.get("updated_at"), str) and blk["updated_at"]:
            corr["block_updated_at"] = blk["updated_at"]
        if corr:
            bee["corr"] = corr
        bees.append(bee)
    return bees


def _queen_refs(boards):
    """`owner/repo#115` -> `#115`; a ref without a trailing #<num> stays whole."""
    refs = []
    for bid in boards:
        m = re.search(r"#\d+\s*$", str(bid))
        refs.append(m.group(0) if m else one_line(bid, 40))
    return refs


def _queen_name(boards):
    refs = _queen_refs(boards)
    return "蜂后 · " + " ".join(refs) if refs else "蜂后"


def queen_bee(board, q, observed):
    """A board's `queen` check-in -> one coordinator bee, or None when it is not
    a usable check-in (no machine+pid, session or pane identity). Always a
    recorded entry: only the live merge in merge_bees may crown it working."""
    if not isinstance(q, dict) or str(q.get("role") or "coordinator") != "coordinator":
        return None
    qc = q.get("corr") if isinstance(q.get("corr"), dict) else {}

    def pick(key):
        v = qc.get(key, q.get(key))
        return v.strip() if isinstance(v, str) and v.strip() else None

    machine, session, pane = pick("machine"), pick("session"), pick("pane")
    workspace = pick("workspace")
    pid = _int_or_none(qc.get("pid", q.get("pid")))
    if isinstance(pid, int) and pid <= 0:
        pid = None
    if not ((machine and pid) or session or pane):
        return None
    at = qc.get("reported_at") or qc.get("at") or q.get("at")
    reported_at = at.strip() if isinstance(at, str) and at.strip() else observed
    bid = str(board.get("board") or "?")
    url = http_url(board.get("url"))
    corr = {"reported_at": reported_at}
    for k, v in (("machine", machine), ("session", session), ("pane", pane),
                 ("workspace", workspace)):
        if v:
            corr[k] = v
    if pid is not None:
        corr["pid"] = pid
    bee = {"id": f"queen-{bid}", "name": _queen_name([bid]),
           "kind": one_line(qc.get("agent", q.get("agent")), 24) or "queen",
           "role": "coordinator", "status": "sleeping", "zone": "resting",
           "fresh": False, "animated": False, "board_recorded": True,
           "source": "board", "boards": [bid],
           "board_urls": {bid: url} if url else {},
           "comment_url": http_url(q.get("comment_url")),
           "queen_reported_at": reported_at,
           "note": NOTE_QUEEN_AWAY,
           "observed_at": reported_at or observed, "corr": corr}
    model = qc.get("model", q.get("model"))
    if isinstance(model, str) and model.strip():
        bee["model"] = one_line(scrub_home(model), 60)
    return bee


def board_need_ok(need, live):
    """A board need stands only while its own block is blocked at the same
    generation — a resumed or superseded block can never re-raise it."""
    blk = live.get((str(need.get("board")), str(need.get("block_key") or "")))
    if blk is None:
        return True                      # the fold vetted it; nothing here disproves
    state, gen = blk
    if state != "blocked":
        return False
    ng, bg = _int_or_none(need.get("generation")), _int_or_none(gen)
    return ng is None or bg is None or ng == bg


def clean_board_need(n):
    """One allowlisted board needs-you card; the url passes only when clickable."""
    return {"id": one_line(n.get("id"), 120)
            or f"board-{n.get('board')}-{n.get('block_key')}",
            "source": "board", "board": one_line(n.get("board"), 80),
            "block_key": one_line(n.get("block_key"), 24),
            "title": one_line(scrub_home(n.get("title"))),
            "gate": one_line(n.get("gate"), 40),
            "reason": one_line(scrub_home(n.get("reason")), 160),
            "url": http_url(n.get("url")),
            "observed_at": n.get("observed_at")
            if isinstance(n.get("observed_at"), str) else None,
            "generation": _int_or_none(n.get("generation"))}


def collect_boards(ctx):
    """Slow source: folded queen boards via `board_fold.py --json` (read-only).
    A run failure propagates so the cache keeps the last good fold; a payload
    reporting empty/partial/error is still a clean observation."""
    script = board_fold_script(ctx)
    if script is None:
        raise Unavailable("board_fold 未接入")
    out = ctx["run"]([sys.executable, str(script), "--json"], timeout=BOARD_TIMEOUT)
    data = json.loads(out)
    if not isinstance(data, dict):
        raise ValueError("board_fold.py output is not a JSON object")
    observed = data.get("observed_at")
    boards, bees, live = [], [], {}
    for raw in (data.get("boards") or [])[:MAX_BOARDS]:
        if not isinstance(raw, dict) or not raw.get("board"):
            continue
        boards.append(clean_board(raw))
        if str(raw.get("status") or "") != "ok":
            continue
        bees += board_bees(raw, observed)
        if qb := queen_bee(raw, raw.get("queen"), observed):
            bees.append(qb)
        for blk in raw.get("blocks") or []:
            if isinstance(blk, dict):
                live[(str(raw["board"]), str(blk.get("key") or ""))] = (
                    str(blk.get("state") or ""), blk.get("generation"))
    needs = [clean_board_need(n) for n in (data.get("needs_you") or [])[:MAX_BOARD_NEEDS]
             if isinstance(n, dict) and board_need_ok(n, live)]
    problems = [one_line(scrub_home(p), 120)
                for p in (data.get("problems") or [])[:8]]
    reason = data.get("reason")
    return {"status": str(data.get("status") or "error"),
            "configured": bool(data.get("configured")),
            "reason": one_line(scrub_home(reason), 160) if reason else None,
            "observed_at": observed, "boards": boards, "bees": bees,
            "needs_you": needs, "problems": problems}


def collect_todo(ctx):
    """Optional boss queue link via `scripts/boss_todo.py list --hive-json` (read-only).
    Returns a compact count + GitHub issue URL so the cockpit links straight to
    GitHub instead of duplicating every to-do line in the Needs-You dock."""
    idle = {"status": "unavailable", "configured": False, "count": 0, "url": None}
    script = ctx.get("todo_script")
    if not script or not Path(str(script)).is_file():
        return idle
    data = json.loads(ctx["run"]([sys.executable, str(script), "list", "--hive-json"],
                                 timeout=BOARD_TIMEOUT))
    if not isinstance(data, dict) or data.get("status") != "ok":
        return idle
    raw_count = data.get("count")
    if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0:
        count = raw_count
    else:
        count = len([n for n in (data.get("needs_you") or []) if isinstance(n, dict)])
    return {"status": "ok", "configured": bool(data.get("configured", True)),
            "count": count, "url": http_url(data.get("url"))}


def _demo_todo(ctx):
    """Clearly fake GitHub boss to-do link when optional boss_todo.py is present."""
    if not BUILTIN_QUOTA.with_name("boss_todo.py").is_file():
        return {"status": "unavailable", "configured": False, "count": 0, "url": None}
    return {"status": "ok", "configured": True, "count": 3,
            "url": "https://example.invalid/demo/todo/issues/1"}


PROJECT_STATES = ("active", "review", "blocked", "done", "paused")
PROJECT_SOURCES = ("issue", "demo")
MAX_PROJECTS = 24


def _project_id(name):
    """Derive a public, leak-free slug solely from the already-scrubbed name."""
    s = re.sub(r"[\s/_·:]+", "-", name.lower())
    s = re.sub(r"[^\w-]+", "", s, flags=re.UNICODE)
    s = re.sub(r"-{2,}", "-", s).strip("-")[:48]
    return s or ("p-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:10])


def clean_project(raw):
    """One allowlisted project-status entry; non-http(s) links are dropped."""
    state = str(raw.get("state") or "active").strip().lower()
    if state not in PROJECT_STATES:
        state = "active"
    name = one_line(scrub_home(raw.get("name")), 48)
    summary = one_line(scrub_home(raw.get("summary")), 200)
    if not name or not summary:
        return None
    pid = _project_id(name)
    updated = one_line(raw.get("updated_at"), 16)
    return {"id": pid, "name": name, "state": state, "summary": summary,
            "updated_at": updated, "url": http_url(raw.get("url"))}


def collect_projects(ctx):
    """Optional project-status strip via `scripts/project_status.py list --hive-json`
    (read-only). Script deleted or issue unconfigured: unavailable, never an error."""
    idle = {"status": "unavailable", "configured": False, "projects": []}
    script = ctx.get("projects_script")
    if not script or not Path(str(script)).is_file():
        return idle
    argv = [sys.executable, str(script), "list", "--hive-json",
            *ctx.get("projects_args", ())]
    data = json.loads(ctx["run"](argv, timeout=BOARD_TIMEOUT))
    if not isinstance(data, dict) or data.get("status") != "ok":
        return idle
    source = data.get("source")
    if source not in PROJECT_SOURCES:
        source = "issue"
    items = []
    for raw in (data.get("projects") or [])[:MAX_PROJECTS]:
        if isinstance(raw, dict) and (cleaned := clean_project(raw)):
            items.append(cleaned)
    return {"status": "ok", "configured": bool(data.get("configured", True)),
            "source": source, "issue_url": http_url(data.get("issue_url")),
            "projects": items}


def _demo_projects(ctx):
    """The script's built-in public demo projects: --demo never reads local config or gh."""
    return collect_projects({"run": default_run, "projects_args": ["--demo"],
                             "projects_script": BUILTIN_QUOTA.with_name("project_status.py")})


GPU_STATES = ("rogue", "claimed", "idle_locked", "free")
GPU_HOST_REASONS = ("ssh_unreachable", "timeout", "nvidia_smi_failed",
                    "nvidia_smi_missing", "no_gpus", "transport_error")
GPU_SOURCES = ("config", "demo")
MAX_GPU_HOSTS, MAX_GPUS = 8, 16
GPU_TIMEOUT = 40.0


def _gpu_num(v, hi):
    """A non-negative int no larger than `hi`, else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0:
        return None
    return int(min(v, hi))


def _gpu_word(v, limit=48):
    """A display word with no path or home fragments."""
    s = one_line(scrub_home(v), limit) if isinstance(v, str) else ""
    return "" if re.search(r"[/\\~]", s) else s


def clean_gpu(raw):
    idx = _gpu_num(raw.get("index"), 255)
    if idx is None or raw.get("state") not in GPU_STATES:
        return None
    owner, ro = None, raw.get("owner")
    if isinstance(ro, dict):
        age = ro.get("age_hours")
        owner = {"project": _gpu_word(ro.get("project")), "name": _gpu_word(ro.get("name")),
                 "department": _gpu_word(ro.get("department"), 32),
                 "age_hours": round(float(age), 1) if not isinstance(age, bool)
                 and isinstance(age, (int, float)) and 0 <= age < 1e6 else None}
    return {"index": idx, "name": _gpu_word(raw.get("name"), 40),
            "mem_used_mib": _gpu_num(raw.get("mem_used_mib"), 10**7),
            "mem_total_mib": _gpu_num(raw.get("mem_total_mib"), 10**7),
            "util_pct": _gpu_num(raw.get("util_pct"), 100),
            "state": raw["state"], "owner": owner}


def clean_gpu_host(raw):
    hid = raw.get("id")
    if not isinstance(hid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", hid):
        return None
    label = _gpu_word(raw.get("label"), 40) or hid
    if raw.get("status") != "ok":
        reason = raw.get("reason")
        return {"id": hid, "label": label, "status": "error",
                "reason": reason if reason in GPU_HOST_REASONS else "transport_error",
                "gpus": [], "counts": dict.fromkeys(GPU_STATES, 0)}
    gpus = [g for r in (raw.get("gpus") or [])[:MAX_GPUS]
            if isinstance(r, dict) and (g := clean_gpu(r))]
    counts = dict.fromkeys(GPU_STATES, 0)
    for g in gpus:
        counts[g["state"]] += 1
    return {"id": hid, "label": label, "status": "ok", "gpus": gpus, "counts": counts}


def collect_gpus(ctx):
    """Optional GPU strip via `scripts/gpu_status.py list --hive-json` (read-only).
    Script deleted or config missing: unavailable, never an error. Only allowlisted
    keys pass; no ssh alias, directory or raw error text reaches the page."""
    idle = {"status": "unavailable", "configured": False, "hosts": []}
    script = ctx.get("gpu_script")
    if not script or not Path(str(script)).is_file():
        return idle
    argv = [sys.executable, str(script), "list", "--hive-json", *ctx.get("gpu_args", ())]
    try:
        data = json.loads(ctx["run"](argv, timeout=GPU_TIMEOUT))
    except Exception as e:                           # noqa: BLE001
        raise RuntimeError(f"gpu status script failed ({type(e).__name__})") from None
    if not isinstance(data, dict) or data.get("status") not in ("ok", "partial", "error"):
        return idle
    if data.get("status") == "error" and not data.get("hosts"):
        detail = _gpu_word(data.get("detail"), 120)
        return {"status": "error", "configured": True, "hosts": [],
                "reason": "config_invalid", **({"detail": detail} if detail else {})}
    hosts = [h for r in (data.get("hosts") or [])[:MAX_GPU_HOSTS]
             if isinstance(r, dict) and (h := clean_gpu_host(r))]
    ok = sum(1 for h in hosts if h["status"] == "ok")
    th = data.get("thresholds") if isinstance(data.get("thresholds"), dict) else {}
    return {"status": "ok" if hosts and ok == len(hosts) else ("partial" if ok else "error"),
            "configured": True,
            "source": data.get("source") if data.get("source") in GPU_SOURCES else "config",
            "thresholds": {"busy_mem_mib": _gpu_num(th.get("busy_mem_mib"), 10**7),
                           "busy_util_pct": _gpu_num(th.get("busy_util_pct"), 100)},
            "hosts": hosts}


def _demo_gpus(ctx):
    """The script's built-in public demo host: --demo never reads local config or ssh."""
    return collect_gpus({"run": default_run, "gpu_args": ["--demo"],
                         "gpu_script": BUILTIN_QUOTA.with_name("gpu_status.py")})


MODEL_POOL_KEYS = ("status", "configured", "source", "reason", "floors", "active", "unused")
MODEL_POOL_SOURCES = ("config", "builtin", "demo")


def collect_model_pool(ctx):
    """Optional model-pool card via `scripts/model_pool.py --hive-json` (read-only).
    Script deleted: a clean unavailable, never an error. No path reaches the page:
    `source` must be one of the fixed words, a reason that looks like a path is
    replaced, and a failed run is reported by its exception type alone (its text
    can hold the script path)."""
    script = ctx.get("model_pool_script")
    if not script or not Path(str(script)).is_file():
        return {"status": "unavailable"}
    argv = [sys.executable, str(script), "--hive-json", *ctx.get("model_pool_args", ())]
    try:
        data = json.loads(ctx["run"](argv, timeout=FAST_TIMEOUT))
    except Exception as e:                           # noqa: BLE001
        raise RuntimeError(f"model pool script failed ({type(e).__name__})") from None
    if not isinstance(data, dict) or data.get("status") not in ("ok", "error") \
            or data.get("source") not in MODEL_POOL_SOURCES:
        return {"status": "unavailable"}
    out = {k: data[k] for k in MODEL_POOL_KEYS if k in data}
    if "reason" in out and (not isinstance(out["reason"], str)
                            or re.search(r"[/\\~]", out["reason"])):
        out["reason"] = "配置有误"
    return out


def _demo_model_pool(ctx):
    """The script's built-in public defaults: --demo never reads the local config."""
    return collect_model_pool({"run": default_run, "model_pool_args": ["--demo"],
                               "model_pool_script": BUILTIN_QUOTA.with_name("model_pool.py")})


def find_status_script(env=None):
    """muse-swarm status.py: an explicit hook wins (even if missing: the query
    then fails visibly); otherwise the usual per-client skill dirs."""
    env = os.environ if env is None else env
    if hook := env.get("MUSEHIVE_STATUS_SCRIPT", "").strip():
        return Path(hook).expanduser()
    home = Path.home()
    for rel in (".claude/skills/queen/scripts/status.py",
                ".codex/skills/queen/scripts/status.py",
                ".gemini/config/skills/queen/scripts/status.py",
                ".config/devin/skills/queen/scripts/status.py",
                Path("projects", "tools", "muse-swarm", "queen", "scripts", "status.py")):
        if (home / rel).is_file():
            return home / rel
    return None


TASK_STATE_MAP = {  # backend state -> (zone, status, fresh, animated)
    "running": ("working", "running", True, True),
    "stalled": ("attention", "stalled", True, False),
    "ok": ("resting", "进程正常退出", False, False),
    "stopped": ("resting", "已手动停止", False, False),
}


def task_bee(job):
    """One job = one card. State is read from the backend, never recomputed."""
    jid = str(job.get("id"))
    role = str(job.get("role") or "")
    state = job.get("state")
    if state in TASK_STATE_MAP:
        zone, status, fresh, animated = TASK_STATE_MAP[state]
    elif state in ("failed", "timeout", "no-start", "gone"):
        zone, status, fresh, animated = "attention", state, False, False
    else:
        zone, status, fresh, animated = "resting", str(state), False, False
    return {"id": jid, "name": jid, "source": "swarm_status",
            "kind": job.get("client") or "swarm", "role": role,
            "role_label": job.get("role_label") or ROLE_LABELS.get(role, role) or "任务蜂",
            "model": job.get("model") or "Model not reported",
            "client": job.get("client"), "task_id": jid, "task_state": state,
            "repo": job.get("repo"), "sha": job.get("sha"),
            "started": job.get("started"), "last_output": job.get("last_output"),
            "idle_seconds": job.get("idle_seconds"), "pid": job.get("pid"),
            "exit": job.get("exit"),
            "observed_at": job.get("last_output") or job.get("started"),
            "zone": zone, "status": status, "fresh": fresh, "animated": animated}


def collect_tasks(ctx):
    """Fast source: `status.py --json` of the local muse-swarm. Any failure is
    a clean observation of status 'error', never an exception."""
    script = ctx.get("status_script")
    if script is None:
        return {"status": "unconfigured", "bees": [], "jobs": [], "note": ""}
    try:
        data = json.loads(ctx["run"]([sys.executable, str(script), "--json"], FAST_TIMEOUT))
        if not isinstance(data, dict) or data.get("version") != 1 \
                or not isinstance(data.get("jobs"), list):
            raise ValueError("unexpected status payload")
        jobs = [j for j in data["jobs"] if isinstance(j, dict) and j.get("id")][:MAX_TASKS]
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "bees": [], "jobs": [], "note": NOTE_TASKS_ERROR,
                "error": one_line(scrub_home(f"{type(e).__name__}: {e}"), 120)}
    if not jobs:
        return {"status": "ok", "bees": [], "jobs": [], "note": NOTE_TASKS_EMPTY}
    return {"status": "ok", "bees": [task_bee(j) for j in jobs], "jobs": jobs, "note": ""}


def _demo_tasks(ctx):
    return {"status": "unconfigured", "bees": [], "jobs": [], "note": ""}


# ---------- demo -------------------------------------------------------------

def demo_ctx():
    stamp = now_iso()
    return {"stamp": stamp}


def _demo_local(ctx):
    stamp = ctx["stamp"]
    bees = [
        {"id": "proc-codex-4242", "name": "codex #4242", "kind": "codex",
         "mode": "headless", "status": "working", "zone": "working", "fresh": True,
         "source": "local_proc", "observed_at": stamp},
        {"id": "proc-devin-5311", "name": "devin #5311", "kind": "devin",
         "mode": "interactive", "status": "working", "zone": "working", "fresh": True,
         "source": "local_proc", "observed_at": stamp},
    ]
    gate = {"load": 3.4, "cores": 8, "load_factor": 1.0, "limit": 8.0,
            "io_avg10": 4.2, "io_state": "ok", "io_max": 30.0, "verdict": "ok",
            "reason": None, "source": "演示数据", "observed_at": stamp}
    return {"status": "ok", "bees": bees, "gate": gate}


def _demo_fleet(ctx):
    stamp = ctx["stamp"]
    panes = [
        {"id": "pane-w1:p1", "name": "蜂后 queen", "kind": "claude", "pane": "w1:p1",
         "workspace": "w1", "workspace_label": "demo 蜂巢", "title": "分派 W2 蜂巢驾驶舱",
         "class": "working", "labels": {}, "status": "working", "zone": "working",
         "fresh": True, "role": "coordinator", "model": "Claude · demo",
         "source": "fleet", "observed_at": stamp},
        {"id": "pane-w1:p2", "name": "scout", "kind": "claude", "pane": "w1:p2",
         "workspace": "w1", "workspace_label": "demo 蜂巢", "title": "等 E074 的远端结果",
         "class": "waiting", "labels": {"waiting": "waiting E074 ~6:45"},
         "status": "idle", "zone": "attention", "fresh": True,
         "source": "fleet", "observed_at": stamp},
        {"id": "pane-w1:p3", "name": "guard", "kind": "codex", "pane": "w1:p3",
         "workspace": "w1", "workspace_label": "demo 蜂巢", "title": "评审措辞等你拍板",
         "class": "working", "labels": {"need": "等拍板：W3 是否合并"},
         "status": "working", "zone": "attention", "fresh": True,
         "source": "fleet", "observed_at": stamp},
    ]
    needs = [{"id": "need-pane-w1:p3", "source": "fleet",
              "reason": "标签 need: 等拍板：W3 是否合并", "pane": "w1:p3",
              "workspace": "w1", "workspace_label": "demo 蜂巢", "agent": "codex",
              "title": "评审措辞等你拍板", "observed_at": stamp}]
    return {"status": "ok", "bees": panes, "needs_you": needs}


def _demo_sessions(ctx):
    stamp = ctx["stamp"]
    bees = [{"id": "session-rest-01", "name": "rest-01", "kind": "claude",
             "role": "worker", "model": "Claude · demo", "status": "sleeping",
             "zone": "resting", "fresh": False, "source": "session",
             "observed_at": stamp}]
    return {"status": "ok", "mode": "demo",
            "note": "演示蜂巢 — 展示用数据，不是真实蜂群。", "bees": bees}


def _demo_quota(ctx):
    stamp = ctx["stamp"]
    vendors = [
        {"vendor": "claude", "status": "ok", "note": None, "windows": [
            {"name": "5h", "remaining_text": "72%", "pct": 72.0,
             "reset_at": "12-01 01:00", "observed_at": stamp}]},
        {"vendor": "codex", "status": "ok", "note": None, "windows": [
            {"name": "日", "remaining_text": "41%", "pct": 41.0,
             "reset_at": "11-30 08:00", "observed_at": stamp},
            {"name": "周", "remaining_text": "63%", "pct": 63.0,
             "reset_at": "12-05 08:00", "observed_at": stamp}]},
        {"vendor": "devin", "status": "unavailable",
         "note": "未知 · 该版本的读取方式仅支持 macOS", "windows": []},
        {"vendor": "antigravity", "status": "ok", "note": None, "windows": [
            {"name": "周", "remaining_text": "18%", "pct": 18.0,
             "reset_at": "12-04 12:00", "observed_at": stamp}]},
    ]
    return {"status": "partial", "reason": None, "observed_at": stamp,
            "vendors": vendors}


def _demo_config(ctx):
    stamp = ctx["stamp"]
    sections = [
        {"heading": "阵容 · 本机默认", "columns": ["角色", "选择", "来源"], "rows": [
            ["工蜂", "Claude 子代理，否则 Devin", "内置默认（queen/references/lineup.md）"],
            ["守卫蜂", "claude / haiku", "内置默认（queen/references/lineup.md）"],
            ["侦察蜂", "verify-review.md 的第一个侦察蜂", "内置默认（queen/references/lineup.md）"]]},
        {"heading": "合并规则 · queen demo", "columns": ["类别", "范围", "合并前要的记录"], "rows": [
            ["第 1 类", "docs/tests/tooling", "guard 蜂跑测试"],
            ["第 2 类", "产品代码", "guard + scout 评审"],
            ["第 3 类", "公开界面与安全", "用户在 PR 上亲自验收"]],
         "note": "演示数据"},
    ]
    return {"status": "ok", "observed_at": stamp, "sections": sections}


def _demo_plugins(ctx):
    stamp = ctx["stamp"]
    return {"status": "ok", "plugins": [
        {"id": "demo-board", "title": "演示面板 · demo panel", "status": "ok",
         "observed_at": stamp, "section_count": 2}]}


def _demo_boards(ctx):
    """A clearly fake board: example.invalid URLs only, board_fold.py never runs."""
    stamp = ctx["stamp"]
    url = "https://example.invalid/demo/example/issues/1"
    board = {"board": "demo/example#1", "url": url, "title": "演示看板 · demo board",
             "status": "ok", "reason": "", "observed_at": stamp, "plan_id": "demo-plan",
             "summary": {"total": 3, "done": 1, "working": 1, "blocked": 1},
             "blocks": [
                 {"key": "1", "title": "演示块 · 已完成的骨架", "state": "done",
                  "generation": 1, "worker_label": "claude/demo · bee-1",
                  "deliverable_url": None, "comment_url": None,
                  "blocked_reason": None, "blocked_gate": None, "updated_at": stamp},
                 {"key": "2", "title": "演示块 · 进行中的接线", "state": "working",
                  "generation": 1, "worker_label": "claude/demo · bee-2",
                  "deliverable_url": None, "comment_url": url,
                  "blocked_reason": None, "blocked_gate": None, "updated_at": stamp},
                 {"key": "3", "title": "演示块 · 等拍板的合并", "state": "blocked",
                  "generation": 1, "worker_label": "codex/demo · bee-3",
                  "deliverable_url": url + "#delivered", "comment_url": url,
                  "blocked_reason": "等你拍板：演示硬闸是否放行",
                  "blocked_gate": "merge", "updated_at": stamp}]}
    queen = {"id": "queen-demo/example#1", "name": "蜂后 · #1", "kind": "claude",
             "role": "coordinator", "model": "Claude · demo", "status": "sleeping",
             "zone": "resting", "fresh": False, "animated": False,
             "board_recorded": True, "source": "board",
             "boards": ["demo/example#1"], "board_urls": {"demo/example#1": url},
             "comment_url": url, "queen_reported_at": stamp,
             "note": NOTE_QUEEN_AWAY,
             "corr": {"machine": socket.gethostname().split(".")[0], "pid": 4242,
                      "session": "demo-queen-session", "pane": "w1:p1",
                      "reported_at": stamp},
             "observed_at": stamp}
    bees = [
        queen,
        {"id": "board-demo/example#1#2", "name": "demo bee-2", "kind": "claude",
         "role": "worker", "model": "Claude · demo", "status": "working",
         "board_state": "working", "zone": "working", "fresh": False,
         "animated": False, "board_recorded": True, "source": "board",
         "board": "demo/example#1", "block_key": "2",
         "title": "演示块 · 进行中的接线", "deliverable_url": None,
         "comment_url": url, "generation": 1, "observed_at": stamp},
        {"id": "board-demo/example#1#3", "name": "demo bee-3", "kind": "codex",
         "role": "worker", "model": "Codex · demo", "status": "blocked",
         "board_state": "blocked", "zone": "attention", "fresh": False,
         "animated": False, "board_recorded": True, "source": "board",
         "board": "demo/example#1", "block_key": "3",
         "title": "演示块 · 等拍板的合并", "deliverable_url": url + "#delivered",
         "comment_url": url, "generation": 1, "observed_at": stamp},
    ]
    needs = [{"id": "demo/example#1::demo-need-3", "source": "board",
              "board": "demo/example#1", "block_key": "3",
              "title": "演示块 · 等拍板的合并", "gate": "merge",
              "reason": "等你拍板：演示硬闸是否放行", "url": url,
              "observed_at": stamp, "generation": 1}]
    return {"status": "ok", "configured": True, "reason": None,
            "observed_at": stamp, "boards": [board], "bees": bees,
            "needs_you": needs, "problems": []}


# ---------- entity correlation ------------------------------------------------

def _strip_volatile(v):
    """Drop observed_at everywhere below: wall-clock freshness is payload, not
    semantic state — a refresh that changes nothing else must not churn the ETag."""
    if isinstance(v, dict):
        return {k: _strip_volatile(x) for k, x in v.items() if k != "observed_at"}
    if isinstance(v, list):
        return [_strip_volatile(x) for x in v]
    return v


def _corr_keys(bee):
    """Normalized explicit correlation keys — all self-reported, never inferred."""
    corr = bee.get("corr") or {}
    return {"claim_token": corr.get("claim_token"),
            "session": corr.get("session") or corr.get("session_token")
            or corr.get("token"),
            "pane": corr.get("pane") or bee.get("pane"),
            "workspace": corr.get("workspace") or bee.get("workspace"),
            "generation": _int_or_none(corr.get("generation")),
            "block_updated_at": corr.get("block_updated_at")}


def _attach_board(hit, bb):
    """Stamp the board side onto a live bee; the pane/session keeps its identity,
    status and fresh flag (live animation follows the OS observation only)."""
    hit["sources"] = sorted(set(hit.get("sources") or [hit["source"]]) | {"board"})
    for k in ("board", "block_key", "deliverable_url", "comment_url",
              "generation", "board_state"):
        if bb.get(k) is not None:
            hit[k] = bb[k]
    if bb.get("model") and (not hit.get("model") or hit["model"] == "Model not reported"):
        hit["model"] = bb["model"]
    if bb.get("role") and not hit.get("role"):
        hit["role"] = bb["role"]


def _board_target(bb, targets, key, taken):
    """The fleet/session bee a board bee may merge into on one explicit
    correlation `key`; merge_bees runs the passes strongest-first
    (claim_token, session, pane) and a target in `taken` is already spoken
    for — one board bee each. Keys both sides carry but disagree on veto the
    match; a bare pane match must additionally carry a fresh block-updated
    stamp of its own (pane ids are reused after a herdr restart, and a
    board/bee observed_at fallback would defeat that guard) plus a matching
    workspace. Name/model/time similarity is nothing."""
    bc = _corr_keys(bb)
    if not bc[key]:
        return None
    if key == "pane":
        age = age_seconds(bc["block_updated_at"])
        if age is None or age >= MERGE_FRESH_S:
            return None                # no block stamp of its own: pane ids lie
    for t in targets:
        if id(t) in taken:
            continue
        tc = _corr_keys(t)
        if tc[key] != bc[key]:
            continue
        if key == "claim_token":
            return t
        if bc["claim_token"] and tc["claim_token"] \
                and bc["claim_token"] != tc["claim_token"]:
            continue                          # a different claim: not this bee
        if bc["generation"] is not None and tc["generation"] is not None \
                and bc["generation"] != tc["generation"]:
            continue
        if key == "session":
            return t
        if bc["session"] and tc["session"] and bc["session"] != tc["session"]:
            continue
        if bc["workspace"] and tc["workspace"] \
                and bc["workspace"] != tc["workspace"]:
            continue
        return t
    return None


def _same_queen(a, b):
    """Two board queen check-ins are the same coordinator iff they share an
    explicit identity: the (machine, pid) pair, or the session, or the pane.
    Machines compare case-insensitively and a disagreement vetoes every key —
    pane ids are machine-local, so a bare pane match counts only when both
    check-ins name the same machine or neither names one."""
    ca, cb = a.get("corr") or {}, b.get("corr") or {}
    ma = str(ca.get("machine") or "").strip().lower()
    mb = str(cb.get("machine") or "").strip().lower()
    if ma and mb and ma != mb:
        return False
    if ma and ma == mb and isinstance(ca.get("pid"), int) \
            and ca["pid"] == cb.get("pid"):
        return True
    if ca.get("session") and ca["session"] == cb.get("session"):
        return True
    return ma == mb and bool(ca.get("pane")) and ca["pane"] == cb.get("pane")


def _queen_group(group):
    """One coordinator bee for 1..n same-identity check-ins: every reporting
    board is listed, and name/model/stamps follow the freshest check-in."""
    def rep(q):
        return iso_epoch((q.get("corr") or {}).get("reported_at")) or 0.0
    ordered = sorted(group, key=rep)
    base = dict(ordered[-1])
    boards = sorted({bid for q in group for bid in q.get("boards") or []})
    urls, corr = {}, {}
    for q in group:
        urls.update(q.get("board_urls") or {})
    for q in ordered:                       # the freshest check-in wins each key
        corr.update({k: v for k, v in (q.get("corr") or {}).items()
                     if v is not None})
    base.update({"id": "queen-" + "+".join(boards), "name": _queen_name(boards),
                 "boards": boards, "board_urls": urls, "corr": corr,
                 "queen_reported_at": corr.get("reported_at"),
                 "observed_at": corr.get("reported_at") or base.get("observed_at")})
    return base


def _aggregate_queens(queens):
    """Many-to-one fold of board queen check-ins on shared identity keys."""
    parent = list(range(len(queens)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(queens)):
        for j in range(i):
            if _same_queen(queens[i], queens[j]):
                parent[find(i)] = find(j)
    groups = {}
    for i, q in enumerate(queens):
        groups.setdefault(find(i), []).append(q)
    return [_queen_group(g) for g in groups.values()]


def _queen_target(q, live, procs, hostname):
    """The live bee a coordinator merges into, or None when nothing proves the
    queen session runs here. A check-in naming a different machine can never
    claim a local proc, pane or session. Explicit session/pane keys try fleet
    panes and fresh session records first — the pane key only on a check-in
    fresh itself and never against a contradicting workspace, since pane ids
    are recycled like pids; then (machine, pid) tries local processes — but
    only when the process provably started before the check-in, so a PID
    recycled by an unrelated process can never steal the crown."""
    qc = q.get("corr") or {}
    machine, pid = qc.get("machine"), qc.get("pid")
    if machine and hostname \
            and machine.strip().lower() != hostname.strip().lower():
        return None                  # a queen on another machine claims nothing here
    for key in ("session", "pane"):
        if not qc.get(key):
            continue
        if key == "pane":
            age = age_seconds(qc.get("reported_at"))
            if age is None or age >= MERGE_FRESH_S:
                continue             # a stale or undated check-in's pane id lies
        for t in live:
            tc = _corr_keys(t)
            if tc[key] != qc[key]:
                continue
            if key == "pane" and qc.get("workspace") and tc["workspace"] \
                    and qc["workspace"] != tc["workspace"]:
                continue
            return t
    if not (machine and hostname and isinstance(pid, int) and pid > 0):
        return None
    for p in procs:
        if p.get("pid") != pid:
            continue
        started = p.get("started_at")
        rep = iso_epoch(qc.get("reported_at"))
        if started is not None and rep is not None \
                and started <= rep + PID_REUSE_GRACE_S:
            return p
        return None                # same pid but too young or unverifiable: reused
    return None


def _attach_queen(hit, q):
    """Crown the live bee a coordinator verified against: it keeps its live
    identity, freshness and status, and gains the 蜂后 name, boards and links.
    Wings flutter only on a live process or a live working pane — a session
    record is still only a record."""
    hit["sources"] = sorted(set(hit.get("sources") or [hit["source"]]) | {"board"})
    hit["name"], hit["role"] = q["name"], "coordinator"
    hit["boards"], hit["board_urls"] = q.get("boards") or [], \
        q.get("board_urls") or {}
    for k in ("comment_url", "queen_reported_at"):
        if q.get(k) is not None:
            hit[k] = q[k]
    if q.get("model") and (not hit.get("model") or hit["model"] == "Model not reported"):
        hit["model"] = q["model"]
    src = hit.get("source")
    if src == "local_proc" or (src == "fleet" and hit.get("status") == "working"):
        hit["status"], hit["zone"], hit["fresh"], hit["animated"] = \
            "working", "working", True, True
    else:
        hit["animated"] = False    # idle/waiting pane or a record: honest wings


def merge_bees(bees, hostname=None):
    """Fold session-record bees into pane bees and board-record bees into
    pane/session bees — only when both sides explicitly carry the same
    correlation key. Board folds run three ordered passes (claim_token, then
    session, then pane) so the strongest shared key wins, and each target
    absorbs at most ONE board bee: another block on the same session or pane
    stays its own, clearly labeled board bee.

    Board queen check-ins are folded apart from worker blocks: Step A
    aggregates every check-in that shares a (machine, pid), session or pane
    identity into ONE coordinator bee carrying all its boards; Step B merges
    that bee into a live process/pane/record on explicit keys plus a strict
    anti-PID-reuse timestamp check. A coordinator nothing live matches keeps
    resting — the hive never pretends an away queen is working."""
    if hostname is None:
        hostname = socket.gethostname().split(".")[0]
    panes = [b for b in bees if b.get("source") == "fleet"]
    out = []
    for b in bees:
        if b.get("source") != "session":
            out.append(b)
            continue
        corr = b.get("corr") or {}
        token = corr.get("session_token") or corr.get("token")
        age = age_seconds(b.get("observed_at"))
        hit = None
        if age is not None and age < MERGE_FRESH_S:
            for p in panes:
                pc = p.get("corr") or {}
                if (corr.get("pane") and corr["pane"] == p.get("pane")) or \
                   (token and pc.get("session") == token):
                    hit = p
                    break
        if hit is None:
            out.append(b)
            continue
        hit["sources"] = sorted(set(hit.get("sources", [hit["source"]]) + ["session"]))
        hit.setdefault("role", b.get("role"))
        if b.get("model") and b["model"] != "Model not reported":
            hit.setdefault("model", b["model"])
        hit["session_status"] = b.get("status")
    targets = [b for b in out if b.get("source") in ("fleet", "session")]
    queens_raw = [b for b in out if b.get("source") == "board"
                  and b.get("role") == "coordinator"]
    board_side = [b for b in out if b.get("source") == "board"
                  and b.get("role") != "coordinator"]
    taken, hits = set(), {}
    for key in ("claim_token", "session", "pane"):
        for b in board_side:
            if id(b) in hits:
                continue
            hit = _board_target(b, targets, key, taken)
            if hit is not None:
                hits[id(b)] = hit
                taken.add(id(hit))
    result = []
    for b in out:
        if b.get("source") == "board" and b.get("role") == "coordinator":
            continue                    # queen check-ins land via their group
        hit = hits.get(id(b))
        if b.get("source") != "board" or hit is None:
            result.append(b)
        else:
            _attach_board(hit, b)
    live_targets = []
    for b in targets:                   # panes are live; records only when fresh
        if b.get("source") == "fleet":
            live_targets.append(b)
        else:
            age = age_seconds(b.get("observed_at"))
            if age is not None and age < MERGE_FRESH_S:
                live_targets.append(b)
    procs = [b for b in out if b.get("source") == "local_proc"]
    queen_taken = set(taken)        # a pane a worker block claimed stays the worker's
    for q in _aggregate_queens(queens_raw):
        hit = _queen_target(q, live_targets, procs, hostname)
        if hit is None or id(hit) in queen_taken:
            result.append(q)
            continue
        queen_taken.add(id(hit))
        _attach_queen(hit, q)
    active = {b.get("pid") for b in result
              if b.get("source") == "swarm_status" and b.get("pid")
              and b.get("zone") in ("working", "attention")}
    if active:                          # one running worker = one card
        result = [b for b in result
                  if not (b.get("source") == "local_proc" and b.get("pid") in active)]
    return result


def read_queen_claim(ctx):
    """Read-only queen claim file; None on missing / bad JSON / wrong shape."""
    path = ctx.get("queen_file")
    if not path:
        return None
    try:
        claim = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(claim, dict) or isinstance(claim.get("pid"), bool) \
            or not isinstance(claim.get("pid"), int):
        return None
    return claim


def _crown(b, claim):
    b["role"], b["role_label"] = "coordinator", "蜂后"
    b["name"] = claim.get("name") or "蜂后 · 在岗"
    if claim.get("model"):
        b["model"] = claim["model"]
    if claim.get("reported_at"):
        b["queen_reported_at"] = claim["reported_at"]


def _pid_alive_as_claimed(pid, want, proc_dir):
    if want is None:
        return True
    try:
        stat = (Path(proc_dir) / str(pid) / "stat").read_text()
        return int(stat.rpartition(")")[2].split()[19]) == want
    except (OSError, ValueError, IndexError):
        return False


def apply_queen_claim(bees, claim, proc_dir="/proc"):
    """Crown the live local process named by the claim; refuse on PID reuse.
    When no PID matches (queen restarted), fall back to the bee on the claim's
    stable Herdr pane anchor, if any bee exposes that pane."""
    if not claim:
        return bees
    pid = claim["pid"]
    for b in bees:
        if b.get("source") == "local_proc" and b.get("pid") == pid:
            if _pid_alive_as_claimed(pid, claim.get("pid_starttime"), proc_dir):
                _crown(b, claim)
                return bees
            break
    pane = claim.get("herdr_pane")
    if isinstance(pane, str) and pane:
        for b in bees:
            if b.get("pane") == pane:
                _crown(b, claim)
                break
    return bees


# ---------- the cache ---------------------------------------------------------

class Source:
    __slots__ = ("name", "fn", "ttl", "pool", "lock", "value", "observed",
                 "stamp", "error", "fut")

    def __init__(self, name, fn, ttl, pool):
        self.name, self.fn, self.ttl, self.pool = name, fn, ttl, pool
        self.lock = threading.Lock()
        self.value = None          # last good payload; may itself carry status:"unavailable"
        self.observed = None       # ISO stamp of when that value was collected
        self.stamp = None          # monotonic time of the last finished attempt
        self.error = None          # last failure note, kept alongside the old value
        self.fut = None            # the in-flight refresh future


class HiveCache:
    """Per-source TTL + single-flight cache over two lanes, refreshed on demand only."""

    def __init__(self, sources=None, ctx=None, demo=False, force_interval=FORCE_MIN_S):
        self.ctx = ctx or {}
        self.demo = demo
        self.force_interval = force_interval
        self.fast_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hive-fast")
        self.slow_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="hive-slow")
        self._plugin_locks = {}            # per-plugin single-flight for plugin_detail
        self._plugin_locks_guard = threading.Lock()
        self.sources = {}
        for name, spec in (sources or {}).items():
            if isinstance(spec, Source):
                self.sources[name] = spec
            else:
                self.sources[name] = Source(name, spec["fn"], spec["ttl"], spec["pool"])

    def close(self):
        kill_tracked_procs()
        self.fast_pool.shutdown(wait=False, cancel_futures=True)
        self.slow_pool.shutdown(wait=False, cancel_futures=True)

    def _refresh(self, s):
        try:
            val, err = s.fn(self.ctx), None
        except Unavailable as e:
            val, err = {"status": "unavailable", "reason": str(e)}, None
        except Exception as e:                       # noqa: BLE001 - one source must not kill the rest
            val, err = None, f"{type(e).__name__}: {one_line(e, 120)}"
        with s.lock:
            if val is not None:
                s.value, s.observed, s.error = val, now_iso(), None
            else:
                s.error = err                        # last good value + its observed_at stay
            s.stamp = time.monotonic()

    def get(self, force=False):
        """The hive payload. Schedules a refresh only for sources whose TTL expired;
        a request while one is in flight shares it (single-flight per source)."""
        now = time.monotonic()
        cold = []
        for s in self.sources.values():
            with s.lock:
                if force and (s.stamp is None or now - s.stamp >= self.force_interval):
                    s.stamp = None         # forced re-read, rate-limited per source
                busy = s.fut is not None and not s.fut.done()
                expired = s.stamp is None or now - s.stamp >= s.ttl
                if expired and not busy:
                    pool = self.fast_pool if s.pool == "fast" else self.slow_pool
                    s.fut = pool.submit(self._refresh, s)
                    busy = True
                if s.pool == "fast" and busy and s.value is None:
                    cold.append(s.fut)
        if cold:                                   # first paint: give fast lanes a moment
            deadline = time.monotonic() + COLD_WAIT
            for fut in cold:
                with suppress(Exception):
                    fut.result(timeout=max(0.0, deadline - time.monotonic()))
        return self._compose()

    def _snap(self):
        snap = {}
        for name, s in self.sources.items():
            with s.lock:
                snap[name] = {"value": s.value, "observed": s.observed,
                              "error": s.error, "tried": s.stamp is not None,
                              "inflight": s.fut is not None and not s.fut.done()}
        return snap

    def _source_meta(self, name, st):
        s = self.sources[name]
        v = st["value"]
        if v is None:
            status = "collecting" if st["inflight"] or not st["tried"] else "error"
        elif isinstance(v, dict) and v.get("status") == "unavailable":
            status = "unavailable"
        elif st["error"]:
            status = "stale"
        else:
            status = "ok"
        meta = {"status": status, "ttl": s.ttl, "lane": s.pool, "observed_at": st["observed"]}
        if isinstance(v, dict) and isinstance(v.get("reason"), str):
            meta["reason"] = v["reason"]
        if st["error"] and status in ("stale", "error"):
            meta["error"] = st["error"]
        return meta

    def _compose(self):
        snap = self._snap()
        val = {n: s["value"] for n, s in snap.items()}
        bees, needs_you, gate = [], [], None
        for s in snap.values():
            v = s["value"]
            if not isinstance(v, dict):
                continue
            # deep copies: merging stamps sources/session_status onto a bee and
            # the corr strip below mutates it — cached values must stay pristine
            bees += [copy.deepcopy(b) for b in v.get("bees") or [] if isinstance(b, dict)]
            needs_you += [copy.deepcopy(n) for n in v.get("needs_you") or []
                          if isinstance(n, dict)]
            if gate is None and isinstance(v.get("gate"), dict):
                gate = v["gate"]
        bees = merge_bees(bees, self.ctx.get("hostname"))
        bees = apply_queen_claim(bees, read_queen_claim(self.ctx),
                                 self.ctx.get("proc_dir") or "/proc")
        seen_bee, seen_need, uniq_bees, uniq_needs = set(), set(), [], []
        for b in bees:                       # same-generation replays stay one bee
            bid = b.get("id")
            if bid and bid in seen_bee:
                continue
            if bid:
                seen_bee.add(bid)
            uniq_bees.append(b)
        for n in needs_you:
            nid = n.get("id")
            if nid and nid in seen_need:
                continue
            if nid:
                seen_need.add(nid)
            uniq_needs.append(n)
        bees, needs_you = uniq_bees, uniq_needs
        for b in bees:
            # Internal matching keys never reach the wire: corr carries pane,
            # session and the local machine name; started_at is process state.
            for k in ("corr", "started_at", "machine"):
                b.pop(k, None)
        fleet_v = val.get("fleet") or {}
        sess_v = val.get("sessions") or {}
        local_v = val.get("local") or {}
        board_v = val.get("boards") or {}
        board_snap = snap.get("boards")
        quota = val.get("quota") or {"status": "collecting", "vendors": []}
        config = val.get("config") or {"status": "collecting", "sections": []}
        plugins = (val.get("plugins") or {}).get("plugins", [])
        bstatus = board_v.get("status")
        # Any recorded fetch failure — stale-with-value or error-with-none —
        # means the fold could not be verified: coverage says unreachable even
        # when the kept payload still reads status "ok".
        b_err = bool(board_snap and board_snap["error"])
        b_collecting = bool(board_snap and board_snap["value"] is None
                            and not board_snap["tried"])
        if b_err:
            boards_cov = {"connected": False, "configured": True,
                          "partial": False, "note": NOTE_BOARD_UNREACHABLE}
        elif bstatus == "ok" and board_v.get("configured", True) is not False:
            boards_cov = {"connected": True, "partial": False,
                          "configured": True, "note": ""}
        elif bstatus == "partial":
            boards_cov = {"connected": True, "partial": True,
                          "configured": True, "note": NOTE_BOARD_PARTIAL}
        elif bstatus == "error":
            boards_cov = {"connected": False, "configured": True,
                          "partial": False, "note": NOTE_BOARD_UNREACHABLE}
        elif b_collecting:
            boards_cov = {"connected": False, "configured": True,
                          "partial": False, "note": NOTE_BOARD_COLLECTING}
        elif bstatus == "unavailable":
            boards_cov = {"connected": False, "configured": False,
                          "partial": False, "note": NOTE_BOARD_UNAVAILABLE}
        else:
            boards_cov = {"connected": False, "configured": False,
                          "partial": False, "note": NOTE_BOARD_UNCONFIGURED}
        coverage = {
            "panes": {"connected": fleet_v.get("status") == "ok"},
            "processes": {"connected": bool(local_v)},
            "sessions": {"mode": sess_v.get("mode") or (
                "error" if snap.get("sessions", {}).get("error") else "collecting"),
                         "note": sess_v.get("note")},
            "boards": boards_cov,
        }
        tasks_snap, tasks_v = snap.get("tasks"), val.get("tasks")
        task_bees = [b for b in bees if b.get("source") == "swarm_status"]
        if tasks_snap is None:
            ts = {"status": "unconfigured", "note": ""}
        elif isinstance(tasks_v, dict):
            ts = {"status": tasks_v.get("status") or "error", "note": tasks_v.get("note") or ""}
        elif tasks_snap["error"]:
            ts = {"status": "error", "note": NOTE_TASKS_ERROR}
        else:
            ts = {"status": "collecting", "note": ""}
        task_status = {**ts, "count": len(task_bees)}
        coverage["tasks"] = dict(task_status)
        sources = {n: self._source_meta(n, s) for n, s in snap.items()}
        boards = board_v.get("boards") if isinstance(board_v.get("boards"), list) else []
        proj_snap, proj_v = snap.get("projects"), val.get("projects")
        if isinstance(proj_v, dict):
            projects = copy.deepcopy(proj_v)
            if proj_snap and proj_snap["error"]:
                projects["stale"] = True
        elif proj_snap and proj_snap["error"]:
            projects = {"status": "error", "configured": True, "projects": [],
                        "reason": "项目状态读取失败（请检查 gh/网络）"}
        else:
            projects = {"status": "unavailable", "configured": False, "projects": []}
        gpu_snap, gpu_v = snap.get("gpus"), val.get("gpus")
        if isinstance(gpu_v, dict):
            gpus = copy.deepcopy(gpu_v)
            if gpu_snap and gpu_snap["error"]:
                gpus["stale"] = True
        elif gpu_snap and gpu_snap["error"]:
            gpus = {"status": "error", "configured": True, "hosts": [],
                    "reason": "collector_failed"}
        else:
            gpus = {"status": "unavailable", "configured": False, "hosts": []}
        todo_v = val.get("todo")
        todo = copy.deepcopy(todo_v) if isinstance(todo_v, dict) else {
            "status": "unavailable", "configured": False, "count": 0, "url": None}
        content = {"needs_you": needs_you, "bees": bees, "boards": boards,
                   "projects": projects, "todo": todo, "gpus": gpus,
                   "gate": gate, "quota": quota,
                   "model_pool": val.get("model_pool") or {"status": "unavailable"},
                   "config": config, "plugins": plugins, "coverage": coverage,
                   "task_status": task_status, "sources": sources}
        canonical = json.dumps(_strip_volatile(content), ensure_ascii=False,
                               sort_keys=True, separators=(",", ":"), default=str)
        etag = '"' + hashlib.sha256(canonical.encode()).hexdigest()[:24] + '"'
        collecting = [n for n, s in snap.items() if s["inflight"]]
        return {"version": VERSION, "etag": etag,
                "mode": "demo" if self.demo else "live",
                "observed_at": now_iso(), "collecting": collecting, **content}

    def plugin_detail(self, pid):
        """Manual on-demand expansion of one discovered hive-1 plugin (local only)."""
        if self.demo:
            return 403, {"error": "plugin detail expansion is disabled in demo mode"}
        if not PLUGIN_ID_RE.fullmatch(pid):
            return 404, {"error": f"unknown plugin '{pid}'"}
        script = self.ctx.get("hive_script")
        if not script:
            return 404, {"error": "swarm-hive 未接入"}
        if pid not in {p["id"] for p in discover_plugins(script)}:
            return 404, {"error": f"unknown plugin '{pid}'"}
        # Runs on the caller's thread, never on slow_pool: a hung quota/config
        # worker cannot delay an expansion, and expansions cannot starve quota.
        with self._plugin_locks_guard:
            lock = self._plugin_locks.setdefault(pid, threading.Lock())
        with lock:                              # single-flight per plugin id
            try:
                arr = run_hive(self.ctx, pid, PLUGIN_TIMEOUT)
            except subprocess.TimeoutExpired:
                return 504, {"error": f"plugin '{pid}' timed out"}
            except Exception as e:
                return 502, {"error": f"plugin '{pid}' failed: {type(e).__name__}"}
            panel = next((p for p in arr if isinstance(p, dict)
                          and p.get("panel") == pid), None)
            return (200, panel) if panel else (502, {"error": f"plugin '{pid}' returned nothing"})


# ---------- wiring ------------------------------------------------------------

def stop_process_group(proc, grace=0.5):
    """SIGTERM the whole process group, then SIGKILL whatever is still up.
    Grandchildren share the group (start_new_session), so this cannot leak them."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=2)
    for pipe in (proc.stdout, proc.stderr):
        if pipe:
            with suppress(OSError):
                pipe.close()


_RUN_PROCS = set()
_RUN_PROCS_LOCK = threading.Lock()


def kill_tracked_procs():
    """Best-effort kill of every default_run subprocess group still in flight."""
    with _RUN_PROCS_LOCK:
        procs = [p for p in _RUN_PROCS if p.poll() is None]
    for p in procs:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(p.pid, signal.SIGTERM)
    for p in procs:
        with suppress(subprocess.TimeoutExpired):
            p.wait(timeout=0.5)
        if p.poll() is None:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(p.pid, signal.SIGKILL)
            with suppress(subprocess.TimeoutExpired):
                p.wait(timeout=2)
        for pipe in (p.stdout, p.stderr):
            if pipe:
                with suppress(OSError):
                    pipe.close()


def default_run(argv, timeout):
    """Run argv in its own process group; a timeout kills the whole group
    (TERM, then KILL after a short grace) so background grandchildren die too."""
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, errors="replace",
                            start_new_session=True)
    with _RUN_PROCS_LOCK:
        _RUN_PROCS.add(proc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stop_process_group(proc)
        raise
    finally:
        with _RUN_PROCS_LOCK:
            _RUN_PROCS.discard(proc)
    if proc.returncode != 0:
        tail = (err or "").strip().splitlines()[-1:] or [""]
        raise RuntimeError(f"exit {proc.returncode} {one_line(tail[0], 80)}".rstrip())
    return out


def find_hive_script(env=None):
    """The swarm-hive base script: explicit hook first, then each client's skills dir."""
    env = os.environ if env is None else env
    cands = []
    if hook := env.get("MUSEHIVE_HIVE_SCRIPT", "").strip():
        cands.append(Path(hook).expanduser())
    home = Path.home()
    cands += [home / ".claude/skills/swarm-hive/scripts/hive.py",
              home / ".codex/skills/swarm-hive/scripts/hive.py",
              home / ".config/devin/skills/swarm-hive/scripts/hive.py"]
    if sd := env.get("MUSEHIVE_SKILLS_DIR", "").strip():
        cands.append(Path(sd).expanduser() / "swarm-hive/scripts/hive.py")
    return next((p for p in cands if p.is_file()), None)


def default_ctx(roster=None, env=None):
    env = os.environ if env is None else env
    state = env.get("XDG_STATE_HOME", "")
    state = Path(state) if os.path.isabs(state) else Path.home() / ".local/state"
    hs = find_hive_script(env)
    return {"proc_dir": Path(env.get("MUSEHIVE_PROC_DIR") or "/proc"),
            "io_path": env.get("MUSEHIVE_PROC_IO") or "/proc/pressure/io",
            "machine_toml": Path(env.get("MUSEHIVE_MACHINE_TOML")
                                 or state / "my-rules/machine.toml"),
            "queen_file": Path(env.get("MUSEHIVE_QUEEN_FILE")
                               or state / "muse-swarm/queen.json"),
            "roster": roster, "run": default_run, "which": shutil.which,
            "hive_script": hs, "hostname": socket.gethostname().split(".")[0],
            "board_fold_script": find_board_fold_script(env, hs),
            "quota_script": find_quota_script(env),
            "todo_script": BUILTIN_QUOTA.with_name("boss_todo.py"),
            "projects_script": BUILTIN_QUOTA.with_name("project_status.py"),
            "gpu_script": BUILTIN_QUOTA.with_name("gpu_status.py"),
            "model_pool_script": BUILTIN_QUOTA.with_name("model_pool.py"),
            "status_script": find_status_script(env)}


def live_cache(roster=None, demo=False, env=None):
    """The HiveCache the server runs: demo fixture or the live collectors."""
    if demo:
        ctx = demo_ctx()
        return HiveCache({
            "local": {"fn": _demo_local, "ttl": FAST_TTL, "pool": "fast"},
            "fleet": {"fn": _demo_fleet, "ttl": FAST_TTL, "pool": "fast"},
            "sessions": {"fn": _demo_sessions, "ttl": FAST_TTL, "pool": "fast"},
            "quota": {"fn": _demo_quota, "ttl": QUOTA_TTL, "pool": "slow"},
            "config": {"fn": _demo_config, "ttl": SLOW_TTL, "pool": "slow"},
            "plugins": {"fn": _demo_plugins, "ttl": SLOW_TTL, "pool": "slow"},
            "tasks": {"fn": _demo_tasks, "ttl": FAST_TTL, "pool": "fast"},
            "boards": {"fn": _demo_boards, "ttl": BOARD_TTL, "pool": "slow"},
            "projects": {"fn": _demo_projects, "ttl": SLOW_TTL, "pool": "fast"},
            "todo": {"fn": _demo_todo, "ttl": SLOW_TTL, "pool": "fast"},
            "model_pool": {"fn": _demo_model_pool, "ttl": SLOW_TTL, "pool": "fast"},
            "gpus": {"fn": _demo_gpus, "ttl": SLOW_TTL, "pool": "fast"},
        }, ctx=ctx, demo=True)
    ctx = default_ctx(roster, env=env)
    return HiveCache({
        "local": {"fn": collect_local, "ttl": FAST_TTL, "pool": "fast"},
        "fleet": {"fn": collect_fleet, "ttl": FAST_TTL, "pool": "fast"},
        "sessions": {"fn": collect_sessions, "ttl": FAST_TTL, "pool": "fast"},
        "quota": {"fn": collect_quota, "ttl": QUOTA_TTL, "pool": "slow"},
        "config": {"fn": collect_config, "ttl": SLOW_TTL, "pool": "slow"},
        "plugins": {"fn": collect_plugins, "ttl": SLOW_TTL, "pool": "slow"},
        "tasks": {"fn": collect_tasks, "ttl": FAST_TTL, "pool": "fast"},
        "boards": {"fn": collect_boards, "ttl": BOARD_TTL, "pool": "slow"},
        "projects": {"fn": collect_projects, "ttl": BOARD_TTL, "pool": "slow"},
        "todo": {"fn": collect_todo, "ttl": BOARD_TTL, "pool": "slow"},
        "model_pool": {"fn": collect_model_pool, "ttl": SLOW_TTL, "pool": "fast"},
        "gpus": {"fn": collect_gpus, "ttl": BOARD_TTL, "pool": "slow"},
    }, ctx=ctx)
