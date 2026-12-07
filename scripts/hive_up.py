#!/usr/bin/env python3
"""One idempotent entry: crown the queen, start the read-only hive, mount Tailscale Serve, probe.

Stdlib only. Binds 127.0.0.1 only; uses `tailscale serve` only (never funnel, never 0.0.0.0).
"""
import argparse, http.client, json, os, re, shutil, socket, subprocess, sys, tempfile, time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import tracks_registry          # optional: no module or no tracks.tsv -> no check
except ImportError:
    tracks_registry = None
AGENTS = ("agy", "claude", "codex", "devin")
CMD_EXE = "/mnt/c/Windows/System32/cmd.exe"


def state_home():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")


def default_queen_file():
    return Path(os.environ.get("MUSEHIVE_QUEEN_FILE") or state_home() / "muse-swarm" / "queen.json")


def default_subqueens_file():
    return Path(os.environ.get("MUSEHIVE_SUBQUEENS_FILE") or state_home() / "muse-swarm" / "subqueens.json")


# ---------- step 1: queen crown ----------
def read_stat(pid, proc="/proc"):
    try:
        raw = (Path(proc) / str(pid) / "stat").read_text()
    except OSError:
        return None
    rest = raw.rpartition(")")[2].split()
    return rest if len(rest) >= 20 else None


def proc_client(pid, proc="/proc"):
    """Agent name this process runs as (argv0 / argv1 basename, else comm), or None."""
    names = []
    try:
        argv = (Path(proc) / str(pid) / "cmdline").read_bytes().split(b"\0")
        names += [os.path.basename(a.decode(errors="replace")) for a in argv[:2] if a]
    except OSError:
        pass
    try:
        names.append((Path(proc) / str(pid) / "comm").read_text().strip())
    except OSError:
        pass
    return next((n for n in names if n in AGENTS), None)


def find_ancestor_queen(start_pid=None, proc="/proc"):
    pid = start_pid or os.getpid()
    for _ in range(64):
        st = read_stat(pid, proc)
        if not st:
            return None
        client = proc_client(pid, proc) if pid != os.getpid() or start_pid else None
        if client:
            return pid
        pid = int(st[1])
        if pid <= 1:
            return None
    return None


def load_json(path):
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def herdr_anchor(env=None):
    """Stable Herdr pane / tab ids of this session (survive restarts and compaction), or None."""
    env = os.environ if env is None else env
    return tuple((env.get(k) or "").strip() or None for k in ("HERDR_PANE_ID", "HERDR_TAB_ID"))


def proc_identity(pid, st, proc="/proc"):
    """(client, starttime) of a live pid whose stat fields are st."""
    client = proc_client(pid, proc)
    if not client:
        try:
            client = os.path.basename((Path(proc) / str(pid) / "cmdline").read_bytes().split(b"\0")[0].decode()) or None
        except OSError:
            client = None
    try:
        starttime = int(st[19])
    except (ValueError, IndexError, TypeError):
        starttime = None
    return client, starttime


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_json(path, data, prefix):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=prefix)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def write_queen_claim(queen_file, pid=None, model=None, name="蜂后 · 在岗", proc="/proc", env=None):
    """Returns (status, claim). status: written | unchanged | not_found."""
    queen_file = Path(queen_file)
    st = read_stat(pid, proc) if pid else None
    if not st:
        return ("unchanged" if load_json(queen_file).get("pid") else "not_found"), load_json(queen_file) or None
    old = load_json(queen_file)
    if model is None and old.get("pid") == pid and old.get("model"):
        model = old["model"]
    client, starttime = proc_identity(pid, st, proc)
    pane, tab = herdr_anchor(env)
    claim = {"pid": pid, "pid_starttime": starttime, "client": client, "model": model, "name": name,
             "herdr_pane": pane, "herdr_tab": tab, "reported_at": now_utc()}
    atomic_write_json(queen_file, claim, ".queen-")
    return "written", claim


def is_current_queen(queen_file, env=None, start_pid=None, proc="/proc"):
    """Read-only: is this session the crowned queen? Returns (queen, reason, claim|None).
    The Herdr pane anchor wins (it survives PID changes); pid+pid_starttime is the fallback."""
    claim = load_json(queen_file)
    if not claim:
        return False, "no queen claim", None
    pane, _ = herdr_anchor(env)
    held = claim.get("herdr_pane")
    if pane and held:
        if pane == held:
            return True, f"herdr_pane {pane} matches claim", claim
        return False, f"crown held by another pane ({held}); this pane is {pane}", claim
    me = find_ancestor_queen(start_pid, proc)
    if me is None:
        return False, "no agent ancestor process found", claim
    if me != claim.get("pid"):
        return False, f"pid {me} != claim pid {claim.get('pid')}", claim
    want = claim.get("pid_starttime")
    st = read_stat(me, proc)
    if want is not None and (not st or st[19] != str(want)):
        return False, f"pid {me} reused (starttime differs from claim)", claim
    return True, f"pid {me} + starttime match claim", claim


# ---------- sub-queens (分蜂后): one badge per pane, never touches queen.json ----------
def pid_alive(pid, starttime, proc="/proc"):
    st = read_stat(pid, proc) if pid else None
    return bool(st) and (starttime is None or st[19] == str(starttime))


def write_subqueen_claim(subqueens_file, project, pid=None, model=None, name=None, proc="/proc", env=None):
    """Claim a sub-queen badge keyed by Herdr pane (else pid:<pid>). Returns (status, claim)."""
    pane, tab = herdr_anchor(env)
    st = read_stat(pid, proc) if pid else None
    if not pane and not st:
        return "not_found", None
    client, starttime = proc_identity(pid, st, proc) if st else (None, None)
    entries = {k: v for k, v in load_json(subqueens_file).items()
               if isinstance(v, dict) and (not k.startswith("pid:")
                                           or pid_alive(v.get("pid"), v.get("pid_starttime"), proc))}
    key = pane or f"pid:{pid}"
    if model is None and (entries.get(key) or {}).get("model"):
        model = entries[key]["model"]
    claim = {"project": project, "name": name or f"分蜂后 · {project}", "pid": pid if st else None,
             "pid_starttime": starttime, "client": client, "model": model,
             "herdr_pane": pane, "herdr_tab": tab, "reported_at": now_utc()}
    entries[key] = claim
    atomic_write_json(subqueens_file, entries, ".subqueens-")
    return "written", claim


def find_subqueen(entries, env=None, start_pid=None, proc="/proc"):
    """(key, claim, reason) of this session's badge: Herdr pane first, then ancestor pid + starttime."""
    pane, _ = herdr_anchor(env)
    if pane:
        for k, v in entries.items():
            if isinstance(v, dict) and v.get("herdr_pane") == pane:
                return k, v, f"herdr_pane {pane} matches sub-queen claim"
    me = find_ancestor_queen(start_pid, proc)
    if me is None:
        return None, None, "no sub-queen claim for this pane and no agent ancestor process"
    for k, v in entries.items():
        if (isinstance(v, dict) and v.get("pid") == me and not (pane and v.get("herdr_pane"))
                and pid_alive(me, v.get("pid_starttime"), proc)):
            return k, v, f"pid {me} + starttime match sub-queen claim"
    return None, None, f"no sub-queen claim for pid {me}" + (f" or pane {pane}" if pane else "")


def is_current_subqueen(subqueens_file, env=None, start_pid=None, proc="/proc"):
    """Read-only: does this session wear a sub-queen badge? Returns (matched, reason, claim|None)."""
    entries = load_json(subqueens_file)
    if not entries:
        return False, "no sub-queen claims", None
    key, claim, reason = find_subqueen(entries, env, start_pid, proc)
    return key is not None, reason, claim


def retire_subqueen_claim(subqueens_file, start_pid=None, proc="/proc", env=None):
    """Remove this session's badge only. Returns (retired, claim) or (not_found, None)."""
    entries = load_json(subqueens_file)
    key, claim, _ = find_subqueen(entries, env, start_pid, proc)
    if key is None:
        return "not_found", None
    del entries[key]
    atomic_write_json(subqueens_file, entries, ".subqueens-")
    return "retired", claim


# ---------- step 2: server ----------
def listening(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def ensure_server(port, wait=5.0):
    if listening(port):
        return "reused", None
    log = state_home() / "musehive" / f"remote-{port}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as fd:
        subprocess.Popen([sys.executable, str(ROOT / "wizard.py"), "--remote-readonly", "--port", str(port)],
                         stdin=subprocess.DEVNULL, stdout=fd, stderr=fd, start_new_session=True, cwd=str(ROOT))
    end = time.time() + wait
    while time.time() < end:
        if listening(port):
            return "started", str(log)
        time.sleep(0.2)
    return "failed", str(log)


# ---------- step 3: tailscale serve ----------
def parse_tailscale_serve_url(text, port):
    """URL of the https rule proxying to http://127.0.0.1:<port>, else None."""
    cur = None
    for line in (text or "").splitlines():
        m = re.search(r"https://([\w.-]+\.ts\.net)(?::(\d+))?", line)
        if m and not line.lstrip().startswith("|"):
            cur = (m.group(1), m.group(2) or "443")
            continue
        if cur and re.search(rf"proxy\s+https?://(127\.0\.0\.1|localhost):{port}\b", line):
            host, p = cur
            return f"https://{host}" + ("" if p == "443" else f":{p}") + "/"
    return None


def ts_runner(args, timeout):
    if os.path.exists(CMD_EXE):
        cmd = [CMD_EXE, "/c", "tailscale " + " ".join(args)]
    else:
        cmd = ["tailscale", *args]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except OSError as e:
        return 127, "", str(e)


def tailscale_available():
    return os.path.exists(CMD_EXE) or shutil.which("tailscale") is not None


def ensure_tailscale_serve(port, runner=ts_runner):
    """Returns (status, url, note). status: reused | mounted | needs_action."""
    rc, out, err = runner(["serve", "status"], 8)
    url = parse_tailscale_serve_url(out, port) if rc == 0 else None
    if url:
        return "reused", url, ""
    rc, o2, e2 = runner(["serve", "--bg", f"--https={port}", f"http://127.0.0.1:{port}"], 15)
    if rc != 0:
        msg = (e2 or o2 or err or "tailscale serve failed").strip()
        return "needs_action", None, msg
    rc, out, err = runner(["serve", "status"], 8)
    url = parse_tailscale_serve_url(out, port)
    if url:
        return "mounted", url, ""
    return "needs_action", None, (o2 or err or "mounted, but status shows no rule").strip()


# ---------- step 4: probe ----------
def probe_server(port, domain=None):
    host = f"{domain}:{port}" if domain else f"127.0.0.1:{port}"

    def req(method, path):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            c.putrequest(method, path, skip_host=True)
            c.putheader("Host", host)
            c.putheader("Content-Length", "0")
            c.endheaders()
            r = c.getresponse()
            return r.status, r.getheader("Content-Type") or "", r.read()
        except OSError as e:
            return 0, "", str(e).encode()
        finally:
            c.close()

    res, failed, crowned = {}, [], False
    s, ct, _ = req("GET", "/")
    res["index"] = s
    if not (s == 200 and "text/html" in ct):
        failed.append(f"GET / -> {s} {ct} (want 200 text/html)")
    s, _, _ = req("POST", "/api/shutdown")
    res["shutdown"] = s
    if s != 403:
        failed.append(f"POST /api/shutdown -> {s} (want 403)")
    s, _, body = req("GET", "/api/hive")
    res["hive"] = s
    try:
        data = json.loads(body)
        crowned = any(isinstance(b, dict) and b.get("role") == "coordinator" for b in data.get("bees", []))
    except (ValueError, AttributeError):
        data = None
    if s != 200 or data is None:
        failed.append(f"GET /api/hive -> {s} (want 200 + valid JSON)")
    return {"ok": not failed, "status": res, "failed": failed}, crowned


# ---------- main ----------
def main(argv=None):
    ap = argparse.ArgumentParser(description="One-shot idempotent hive setup (queen crown, server, Tailscale Serve, probe).")
    ap.add_argument("--port", type=int, default=8766)
    ap.add_argument("--queen-pid", type=int)
    ap.add_argument("--queen-model", "--model", dest="queen_model")
    ap.add_argument("--queen-name", default="蜂后 · 在岗")
    ap.add_argument("--queen-file", default=None)
    ap.add_argument("--no-tailscale", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--whoami", action="store_true",
                    help="read-only self-check: exit 0 if this session is the queen or a sub-queen, else 1")
    ap.add_argument("--subqueens-file", default=None)
    ap.add_argument("--subqueen", metavar="PROJECT",
                    help="claim a sub-queen badge for PROJECT and exit (never touches queen.json or the server)")
    ap.add_argument("--name", help="sub-queen label (default: 分蜂后 · PROJECT)")
    ap.add_argument("--retire-subqueen", action="store_true", help="drop this session's sub-queen badge and exit")
    ap.add_argument("--tracks-file", default=None, help='tracks.tsv for --subqueen checks ("" disables)')
    ap.add_argument("--allow-unregistered", action="store_true", help="skip the tracks.tsv check for --subqueen")
    a = ap.parse_args(argv)
    qfile = Path(a.queen_file) if a.queen_file else default_queen_file()
    sqfile = Path(a.subqueens_file) if a.subqueens_file else default_subqueens_file()

    def emit(rc, out, text):
        print(json.dumps(out, ensure_ascii=False) if a.json else text)
        return rc

    if a.whoami:
        queen, reason, claim = is_current_queen(qfile, start_pid=a.queen_pid)
        role, sub = ("queen", False) if queen else ("none", False)
        if not queen:
            sub, sreason, sclaim = is_current_subqueen(sqfile, start_pid=a.queen_pid)
            if sub:
                role, reason, claim = "subqueen", sreason, sclaim
            else:
                reason = f"{reason}; {sreason}"
        out = {"queen": queen, "subqueen": sub, "role": role,
               "project": (claim or {}).get("project") if sub else None, "reason": reason,
               "claim_pid": (claim or {}).get("pid"), "claim_herdr_pane": (claim or {}).get("herdr_pane"),
               "herdr_pane": herdr_anchor()[0]}
        label = {"queen": "是蜂后(总蜂后)", "subqueen": f"是分蜂后({out['project']})", "none": "不是蜂后"}[role]
        return emit(0 if role != "none" else 1, out, f"{label}: {reason}")

    if a.subqueen:
        reg = (tracks_registry.load_tracks(a.tracks_file)
               if tracks_registry and not a.allow_unregistered else None)
        if reg is not None and a.subqueen.strip() not in reg.active_slugs():
            known = sorted(reg.active_slugs())
            return emit(2, {"subqueen": "unregistered", "project": a.subqueen, "tracks_file": str(reg.path),
                            "registered": known},
                        f"分蜂后腰牌 refused: '{a.subqueen}' 未登记在 {reg.path} (已登记: {', '.join(known) or '无'})；"
                        "先登记 tracks.tsv，或传 --allow-unregistered 跳过")
        pid = a.queen_pid or find_ancestor_queen()
        status, claim = write_subqueen_claim(sqfile, a.subqueen, pid, a.queen_model, a.name)
        c = claim or {}
        return emit(0 if status == "written" else 1, {"subqueen": status, "file": str(sqfile), "claim": claim},
                    f"分蜂后腰牌 {status}: {c.get('name', '')} (pane {c.get('herdr_pane')}, pid {c.get('pid')})"
                    if claim else f"分蜂后腰牌 {status}: 既无 Herdr pane 也找不到智能体进程")

    if a.retire_subqueen:
        status, claim = retire_subqueen_claim(sqfile, start_pid=a.queen_pid)
        return emit(0 if status == "retired" else 1, {"subqueen": status, "file": str(sqfile), "claim": claim},
                    f"分蜂后腰牌 {status}" + (f": {claim.get('name')}" if claim else ""))

    pid = a.queen_pid or find_ancestor_queen()
    qstatus, claim = write_queen_claim(qfile, pid, a.queen_model, a.queen_name)
    server, log = ensure_server(a.port)
    if a.no_tailscale or not tailscale_available():
        ts, url, note = "skipped", None, ""
    else:
        ts, url, note = ensure_tailscale_serve(a.port)
    domain = re.match(r"https://([^/:]+)", url).group(1) if url else None
    probe, crowned = (probe_server(a.port, domain) if server != "failed"
                      else ({"ok": False, "status": {}, "failed": [f"server not listening (log: {log})"]}, False))
    local = f"http://127.0.0.1:{a.port}/"
    out = {"ok": probe["ok"], "local_url": local, "remote_url": url, "server": server, "queen": qstatus,
           "queen_crowned": crowned, "tailscale": ts, "probe": probe}
    if note:
        out["tailscale_note"] = note
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"1 蜂后王冠  {qstatus}" + (f" (pid {claim.get('pid')}, {claim.get('client')})" if claim and claim.get("pid") else "")
              + f"  | 地图上戴冠: {'是' if crowned else '否'}")
        print(f"2 蜂巢服务  {server}  {local}")
        print(f"3 Tailscale {ts}" + (f"  {note}" if note else ""))
        print(f"4 探针      {'全过' if probe['ok'] else '失败: ' + '; '.join(probe['failed'])}")
        if url:
            print(f"\n手机/iPad 打开: {url}")
    return 0 if probe["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
