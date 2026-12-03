#!/usr/bin/env python3
"""musehive v2: first-boot setup wizard for a computer joining the MuseOS agent swarm. Serves
index.html on 127.0.0.1 only with a per-launch secret token, runs read-only checks, and serializes
declared `run` commands from steps.toml."""
import argparse, fcntl, ipaddress, json, os, re, secrets, signal, subprocess, sys, threading, time, tomllib
import urllib.error, urllib.request, webbrowser
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import hive
import swarm

HERE = Path(__file__).resolve().parent
KEYS = {"id", "group", "title", "check", "run", "manual", "timeout"}
CHECK_TIMEOUT, DEFAULT_TIMEOUT, GRACE_SEC = 10, 10, 15
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]*")
HIVE_PLUGIN_RE = re.compile(r"/api/hive/plugin/([a-z0-9][a-z0-9-]*)")
API_VERSION = 3  # server.json mode stamp: older records without it are never reused

PROFILES = {"lite": ("Swarm Lite", "install.sh --pack swarm"),
            "full": ("Full MuseOS", "my-rules safe-update"),
            "custom": ("Custom checklist", "your own --steps file")}

def xdg_base(env_var, fallback):
    """An XDG base directory; a relative value is invalid per the XDG spec, so it falls back."""
    val = os.environ.get(env_var, "")
    return Path(val) if os.path.isabs(val) else Path(fallback)

def full_steps_candidates():
    """External Full MuseOS checklists in priority order; MUSEHIVE_FULL_STEPS overrides (tests)."""
    if env := os.environ.get("MUSEHIVE_FULL_STEPS", "").strip():
        return [Path(env).expanduser()]
    cfg = xdg_base("XDG_CONFIG_HOME", Path.home() / ".config")
    return [cfg / "museos" / "musehive-steps.toml", cfg / "musehive" / "profile.toml"]

def profile_meta(name, steps_path):
    label, owner = PROFILES[name]
    return {"name": name, "label": label, "owner": owner, "steps": str(steps_path)}

def resolve_steps(steps_arg, profile):
    """Checklist path and profile name. `--steps` wins outright; `auto` is Full MuseOS only
    when an external full-profile file exists, otherwise the bundled Swarm Lite list."""
    if steps_arg is not None:
        return Path(steps_arg), "custom"
    if profile == "lite":
        return HERE / "steps.toml", "lite"
    found = next((p for p in full_steps_candidates() if p.is_file()), None)
    if profile == "full":
        if found is None:
            sys.exit("no Full MuseOS profile file: none of "
                     + ", ".join(str(p) for p in full_steps_candidates()) + " exists")
        return found, "full"
    return (found, "full") if found else (HERE / "steps.toml", "lite")

def load_steps(path):
    """Parse and validate steps.toml; raise ValueError (TOMLDecodeError is one) on any problem."""
    steps = tomllib.loads(Path(path).read_text(encoding="utf-8")).get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("steps.toml needs at least one [[steps]] table")
    seen = set()
    for n, s in enumerate(steps, 1):
        where = f"step {n} ({s.get('id', '?')})"
        if extra := set(s) - KEYS:
            raise ValueError(f"{where}: unknown keys {sorted(extra)}")
        for key in ("id", "group", "title", "check"):
            if not isinstance(s.get(key), str) or not s[key].strip():
                raise ValueError(f"{where}: '{key}' must be a non-empty string")
        if not ID_RE.fullmatch(s["id"]) or s["id"] in seen:
            raise ValueError(f"{where}: id must be unique and use only a-z, 0-9 and '-'")
        seen.add(s["id"])
        action = s.get("run", s.get("manual"))
        if ("run" in s) == ("manual" in s) or not isinstance(action, str) or not action.strip():
            raise ValueError(f"{where}: needs exactly one of 'run' or 'manual', a non-empty string")
        t = s.get("timeout", DEFAULT_TIMEOUT)
        if isinstance(t, bool) or not isinstance(t, (int, float)) or t <= 0:
            raise ValueError(f"{where}: 'timeout' must be a positive number of seconds")
    return steps

def spawn(cmd):
    """Start a shell command in its own process group, stdout and stderr merged, no stdin.
    Steps may use $MUSEHIVE_HOME to reach files inside this checkout."""
    env = dict(os.environ, MUSEHIVE_HOME=str(HERE))
    return subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, errors="replace",
                            bufsize=1, start_new_session=True, env=env)

def stop_group(proc, sig=signal.SIGTERM):
    """Signal the whole process group; fall back to SIGKILL if graceful stop is ignored."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)

def terminate_gracefully(proc):
    stop_group(proc, signal.SIGTERM)
    try:
        proc.wait(timeout=GRACE_SEC)
    except subprocess.TimeoutExpired:
        stop_group(proc, signal.SIGKILL)

def check(step):
    """Run one step's check and describe the result; the check itself must not change anything."""
    proc = spawn(step["check"])
    try:
        out = proc.communicate(timeout=CHECK_TIMEOUT)[0]
    except subprocess.TimeoutExpired:
        stop_group(proc, signal.SIGKILL)
        out = proc.communicate()[0] + f"\ncheck timed out after {CHECK_TIMEOUT}s"
    ok = proc.returncode == 0
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    detail = lines[-1][:200] if lines else ("ready" if ok else "not ready")
    return {"id": step["id"], "group": step["group"], "title": step["title"], "ok": ok,
            "detail": detail, "has_run": "run" in step, "manual": step.get("manual")}

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def reply(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        for k, v in (("Content-Type", ctype), ("Content-Length", len(data)), ("Cache-Control", "no-store")):
            self.send_header(k, str(v))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def local(self):
        return self.host_allowed()

    def host_allowed(self):
        raw = self.headers.get("Host", "")
        if not getattr(self.server, "remote_readonly", False):
            return raw.rsplit(":", 1)[0] in ("127.0.0.1", "localhost")
        raw = raw.strip().lower()
        if raw.startswith("["):
            host = raw[1:].split("]", 1)[0]
        else:
            host = raw.rsplit(":", 1)[0] if raw.count(":") == 1 else raw
        if host in ("127.0.0.1", "localhost") or host in getattr(self.server, "allow_hosts", ()):
            return True
        if host.endswith(".ts.net") and host != ".ts.net":
            return True
        try:
            return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            return False

    def remote_ro(self):
        return getattr(self.server, "remote_readonly", False)

    def authed(self, candidate):
        return bool(candidate) and secrets.compare_digest(candidate, self.server.token)

    def steps(self):
        try:
            return load_steps(self.server.steps_path)
        except (OSError, ValueError) as e:
            self.reply(500, {"error": f"steps.toml: {e}"})

    def do_GET(self):
        if not self.local():
            return self.reply(403, {"error": "this page answers only on 127.0.0.1"})
        u = urlsplit(self.path)
        ro = self.remote_ro()
        if ro and HIVE_PLUGIN_RE.fullmatch(u.path):
            return self.reply(403, {"error": "disabled in remote read-only mode"})
        if u.path == "/":
            qtok = parse_qs(u.query).get("token", [""])[0]
            if not ro and not self.authed(qtok):
                return self.reply(403, {"error": "open the URL with ?token=... printed by wizard.py"})
            html = (HERE / "index.html").read_text(encoding="utf-8") \
                .replace("__WIZARD_TOKEN__", "" if ro else self.server.token) \
                .replace("__REMOTE_READONLY__", "true" if ro else "false")
            return self.reply(200, html.encode("utf-8"), "text/html; charset=utf-8")
        if u.path not in ("/api/status", "/api/roster", "/api/hive") \
                and not HIVE_PLUGIN_RE.fullmatch(u.path):
            return self.reply(404, {"error": "not found"})
        if not ro and not self.authed(self.headers.get("X-Wizard-Token", "")):
            return self.reply(403, {"error": "missing or invalid wizard token"})
        if u.path == "/api/roster":
            return self.reply(200, swarm.snapshot(getattr(self.server, "roster_source", None),
                                                 getattr(self.server, "demo_roster", False)))
        if u.path == "/api/hive":
            return self.hive_api(parse_qs(u.query))
        if m := HIVE_PLUGIN_RE.fullmatch(u.path):
            return self.hive_plugin(m[1])
        if (steps := self.steps()) is not None:
            with ThreadPoolExecutor(max_workers=8) as pool:
                rows = list(pool.map(check, steps))
            self.reply(200, {"steps": rows, "profile": self.server.profile,
                             "ready": bool(rows) and all(s["ok"] for s in rows)})

    def hive_api(self, query):
        """GET /api/hive: always fast, ETag/304 aware, ?force=1 reschedules refreshes."""
        cache = getattr(self.server, "hive", None)
        if cache is None:
            return self.reply(503, {"error": "the hive engine is not attached to this server"})
        payload = cache.get(force=query.get("force") == ["1"])
        inm = self.headers.get("If-None-Match", "")
        if inm == payload["etag"] or inm == f'"{payload["etag"]}"':
            return self.reply(304, b"", headers={"ETag": payload["etag"]})
        self.reply(200, payload, headers={"ETag": payload["etag"]})

    def hive_plugin(self, pid):
        """GET /api/hive/plugin/<id>: manual, authenticated expansion of one plugin."""
        cache = getattr(self.server, "hive", None)
        if cache is None:
            return self.reply(503, {"error": "the hive engine is not attached to this server"})
        code, body = cache.plugin_detail(pid)
        self.reply(code, body)

    def do_POST(self):
        if self.remote_ro():
            return self.reply(403, {"error": "disabled in remote read-only mode"})
        if not self.local() or not self.authed(self.headers.get("X-Wizard-Token", "")):
            return self.reply(403, {"error": "runs start only from the authenticated wizard page"})
        path = urlsplit(self.path).path
        if path == "/api/shutdown":
            return self.stop_console()
        if not (m := re.fullmatch(r"/api/run/([^/?#]+)", path)):
            return self.reply(404, {"error": "not found"})
        if (steps := self.steps()) is None:
            return
        step = next((s for s in steps if s["id"] == m[1]), None)
        if step is None:
            return self.reply(404, {"error": f"no step '{m[1]}' in steps.toml"})
        if "run" not in step:
            return self.reply(400, {"error": f"step '{m[1]}' is manual: run its command yourself"})
        with self.server.lock:
            if self.server.stopping:
                return self.reply(409, {"error": "the console is stopping"})
            if self.server.active_run is not None:
                return self.reply(409, {"error": f"step '{self.server.active_run}' is already running"})
            self.server.active_run = step["id"]
        try:
            self.stream(step)
        finally:
            with self.server.lock:
                self.server.active_run = None

    def stop_console(self):
        """POST /api/shutdown: `stopping` lands under the same lock the run gate uses, so
        no run can start once it is set; the shutdown thread also starts inside the lock,
        so repeated calls see the flag and never spawn a second one. serve_forever() then
        unwinds and the finally in main() runs (record forgotten, hive closed)."""
        with self.server.lock:
            if self.server.active_run is not None:
                return self.reply(409, {"error": f"step '{self.server.active_run}' is still running; "
                                                 f"wait for it to finish before stopping"})
            if not self.server.stopping:
                self.server.stopping = True
                threading.Thread(target=self.server.shutdown, daemon=True).start()
        self.reply(200, {"stopped": True})
        self.wfile.flush()

    def sse(self, event, data):
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def stream(self, step):
        self.send_response(200)
        for k, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-store")):
            self.send_header(k, v)
        self.end_headers()
        limit = step.get("timeout", DEFAULT_TIMEOUT)
        proc, expired = spawn(step["run"]), threading.Event()
        timer = threading.Timer(limit, lambda: (expired.set(), terminate_gracefully(proc)))
        timer.start()
        try:
            self.sse("line", f"$ {step['run']}")
            for line in proc.stdout:
                self.sse("line", line.rstrip("\n"))
            code = proc.wait()
            if expired.is_set():
                self.sse("line", f"stopped: took longer than {limit}s (raise `timeout` in steps.toml)")
            self.sse("exit", code)
        except (BrokenPipeError, ConnectionResetError):
            for _ in proc.stdout:  # let an in-flight install/rollback finish cleanly under the lock
                pass
            proc.wait()
        finally:
            timer.cancel()
            proc.stdout.close()

def serve(steps_path, port=8765, profile="custom", hive=None, remote_readonly=False, allow_hosts=None):
    try:
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        if remote_readonly:   # fixed port, fixed URL: never drift
            raise
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.remote_readonly = bool(remote_readonly)
    server.allow_hosts = tuple(h.strip().lower() for h in (allow_hosts or ()) if h and h.strip()) \
        if remote_readonly else ()
    server.steps_path = Path(steps_path)
    server.profile = profile_meta(profile, server.steps_path)
    server.active_run, server.stopping = None, False
    server.lock, server.token = threading.Lock(), secrets.token_urlsafe(24)
    server.hive = hive
    return server

def state_path():
    """Where a running wizard records its address, so a second launch reuses it (mode 0600: it holds the token)."""
    base = xdg_base("XDG_STATE_HOME", Path.home() / ".local" / "state")
    return base / "musehive" / "server.json"

@contextmanager
def record_lock(path=None):
    """Cross-process lock guarding server.json (server.json.lock): held while reading
    the record, checking pid liveness, dropping a stale record, probing it or writing
    a new one — so a fresh console's record() can never be unlinked as 'stale' by a
    concurrent --stop that had checked a dead pid first."""
    path = path or state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """This console answers on 127.0.0.1 only; a redirect can only lead elsewhere."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def local_opener():
    """127.0.0.1 calls only: never through a proxy, never following redirects."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

def record_url(rec):
    """(urlsplit, token) when rec['url'] is exactly the loopback URL record() writes —
    http://127.0.0.1:<port>/?token=<t> — otherwise (None, None). Anything else is not
    this console's record and is never probed."""
    try:
        u = urlsplit(str(rec.get("url", "")))
        token = parse_qs(u.query).get("token", [""])[0]
        if u.scheme == "http" and u.hostname == "127.0.0.1" and u.port is not None \
                and u.path in ("", "/") and token:
            return u, token
    except (TypeError, ValueError):
        pass
    return None, None

def running(path=None):
    """The record of a wizard that still answers with its token, or None (no record,
    dead pid, foreign URL, no verified answer)."""
    path = path or state_path()
    with record_lock(path):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            os.kill(int(rec["pid"]), 0)
            u, token = record_url(rec)
            if u is None:
                return None
            with local_opener().open(f"http://127.0.0.1:{u.port}/?token={token}", timeout=2) as r:
                return rec if r.status == 200 else None
        except (OSError, ValueError, KeyError, TypeError):
            return None

def record(server, mode, path=None):
    path = path or state_path()
    url = f"http://127.0.0.1:{server.server_address[1]}/?token={server.token}"
    with record_lock(path):
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "url": url, "mode": mode}, f)
    return url

def forget(path=None):
    """Remove the record only while it is still this process's own."""
    path = path or state_path()
    with suppress(OSError, ValueError), record_lock(path):
        if json.loads(path.read_text(encoding="utf-8")).get("pid") == os.getpid():
            path.unlink()

def stop_running(path=None):
    """`musehive --stop`: ask the recorded wizard to stop through its own authenticated
    API. Nothing on the machine is ever signaled: an older musehive that cannot answer
    /api/shutdown is named, and any inconclusive answer exits non-zero instead of
    guessing — 'not running' is only said for a dead pid or a missing record. The
    record lock is held for the whole read-check-probe sequence so a new console's
    record() can never be unlinked here as stale."""
    path = path or state_path()
    with record_lock(path):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            pid = int(rec["pid"])
        except FileNotFoundError:
            print("musehive is not running")
            return
        except (OSError, ValueError, KeyError, TypeError) as e:
            sys.exit(f"musehive --stop: cannot read {path} ({e}); "
                     "remove it yourself once no console runs")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            path.unlink(missing_ok=True)                # the recorded pid is dead: stale record
            print("musehive is not running")
            return
        except OSError:
            pass                                        # alive or undecidable: the probe decides
        u, token = record_url(rec)
        if u is None:
            sys.exit(f"musehive --stop: {path} holds no musehive loopback URL and pid "
                     f"{pid} is alive; not touching it")
        local = local_opener()
        try:
            local.open(f"http://127.0.0.1:{u.port}/?token={token}", timeout=2).close()
        except OSError as e:
            sys.exit(f"musehive --stop: pid {pid} is alive but does not answer as this "
                     f"console's musehive ({e}); not touching it")
        req = urllib.request.Request(f"http://127.0.0.1:{u.port}/api/shutdown", method="POST",
                                     headers={"X-Wizard-Token": token})
        try:
            local.open(req, timeout=5).close()
        except urllib.error.HTTPError as e:
            if e.code == 409:
                with suppress(ValueError, KeyError):
                    sys.exit(json.loads(e.read())["error"])
                sys.exit("a setup step is still running")
            if e.code == 404:
                sys.exit("this musehive is too old to stop itself; "
                         "Ctrl+C it or stop it manually")
            sys.exit(f"stop result unknown (HTTP {e.code}); pid {pid} may still be running")
        except OSError:
            sys.exit(f"stop result unknown; pid {pid} may still be running")
    # The lock is released before the wait: the dying console's own forget() needs it
    # to finish unwinding.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except OSError:
            break
        time.sleep(0.05)
    else:
        sys.exit(f"musehive did not stop within 5s (pid {pid})")
    print(f"musehive stopped (pid {pid})")

def open_browser(url, no_open):
    if not no_open and (sys.platform == "darwin" or any(
            os.environ.get(v) for v in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"))):
        webbrowser.open(url)

def main(argv=None):
    ap = argparse.ArgumentParser(
        description="MuseOS first-boot setup wizard (127.0.0.1 only)",
        epilog="Environment: MUSEHIVE_FULL_STEPS overrides where the Full MuseOS profile is "
               "looked up; MUSEHIVE_SKILLS_DIR points the swarm-skills step at a local pack "
               "checkout; MUSEHIVE_BIN_DIR changes where the musehive launcher installs.")
    ap.add_argument("--port", type=int, default=None,
                    help="port to try first (default 8765; 8766 with --remote-readonly)")
    ap.add_argument("--remote-readonly", action="store_true",
                    help="serve a strictly read-only page for tailscale serve (still 127.0.0.1 only)")
    ap.add_argument("--allow-host", action="append", default=[],
                    help="extra Host name to accept in --remote-readonly mode (repeatable)")
    ap.add_argument("--no-open", action="store_true", help="do not open a browser")
    ap.add_argument("--new", action="store_true", help="start another wizard even if one is running")
    ap.add_argument("--stop", action="store_true",
                    help="stop the running console and exit (never touches an agent)")
    ap.add_argument("--steps", default=None, help="checklist TOML; wins over --profile")
    ap.add_argument("--profile", choices=("auto", "lite", "full"), default="auto",
                    help="setup profile (default auto: the external Full MuseOS checklist only "
                         "when its file exists, otherwise the bundled Swarm Lite)")
    roster = ap.add_mutually_exclusive_group()
    roster.add_argument("--roster", help="read-only session JSON file or directory")
    roster.add_argument("--demo", action="store_true", help="show a clearly labeled example swarm")
    args = ap.parse_args(argv)
    if args.stop:
        return stop_running()
    steps_path, profile = resolve_steps(args.steps, args.profile)
    try:
        load_steps(steps_path)
    except (OSError, ValueError) as e:
        sys.exit(f"{steps_path}: {e}")
    if args.remote_readonly:
        port = args.port if args.port is not None else 8766
        try:
            server = serve(steps_path, port, profile, remote_readonly=True, allow_hosts=args.allow_host,
                           hive=hive.live_cache(roster=args.roster, demo=args.demo))
        except OSError as e:
            sys.exit(f"musehive: port {port} is not available ({e}); remote read-only mode keeps a fixed port")
        server.roster_source, server.demo_roster = args.roster, args.demo
        print(f"musehive remote read-only: http://127.0.0.1:{port}/   (local listen only)\n"
              f"forward with: tailscale serve --bg --https={port} http://127.0.0.1:{port}   (Ctrl+C stops it)",
              flush=True)
        with server, suppress(KeyboardInterrupt):
            try:
                server.serve_forever()
            finally:
                server.hive.close()
        return
    mode = {"api_version": API_VERSION, "profile": profile,
            "steps": str(steps_path.resolve()),
            "roster": args.roster and str(Path(args.roster).resolve()), "demo": args.demo}
    if not args.new and (rec := running()):
        if rec.get("mode") != mode:
            sys.exit(f"musehive: another wizard with other options is running: {rec['url']} (pid {rec['pid']}).\n"
                     f"Use that one, stop it (kill {rec['pid']}), or pass --new to start a second one.")
        print(f"musehive wizard already running: {rec['url']}   (pid {rec['pid']})", flush=True)
        return open_browser(rec["url"], args.no_open)
    server = serve(steps_path, args.port if args.port is not None else 8765, profile,
                   hive=hive.live_cache(roster=args.roster, demo=args.demo))
    server.roster_source, server.demo_roster = args.roster, args.demo
    url = record(server, mode) if not args.new else \
        f"http://127.0.0.1:{server.server_address[1]}/?token={server.token}"
    print(f"musehive wizard [{server.profile['label']}]: {url}   (Ctrl+C stops it)", flush=True)
    open_browser(url, args.no_open)
    with server, suppress(KeyboardInterrupt):
        try:
            server.serve_forever()
        finally:
            forget()
            server.hive.close()

if __name__ == "__main__":
    main()
