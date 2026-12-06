#!/usr/bin/env python3
"""Regenerate docs/demo/index.html: a self-contained static `musehive --demo` snapshot.

Spawns `wizard.py --demo --no-open` on a random port (record isolated in a temp
XDG_STATE_HOME), reads its tokenized URL, fetches /api/hive once the demo
collectors have landed, and injects the payload as a `const DEMO_JSON = {...};`
script block ahead of the page's own <script>. The result renders the cockpit
with zero backend — GitHub Pages can serve it as-is. Stdlib only; the demo
subprocess is killed in `finally` whatever happens.

validate_demo_html() is the single publication gate for the snapshot — the same
function DemoSnapshotTest applies to the checked-in page, so test and generator
can never drift. PRIVATE_PATTERNS likewise backs PrivateRefScanTest, which scans
every tracked file."""
import json, os, re, signal, socket, subprocess, sys, tempfile, time, urllib.request
from contextlib import suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

REPO = Path(__file__).resolve().parent.parent
INDEX, OUT = REPO / "index.html", REPO / "docs" / "demo" / "index.html"
URL_RE = re.compile(r"http://127\.0\.0\.1:\d+/\?token=\S+")
TITLE = "<title>musehive · Local swarm console</title>"
DEMO_TITLE = "<title>musehive · Demo cockpit</title>"
PULSE_TAG = '<script defer src="https://pulse.musetee.org/t.js" data-site="musehive-demo"></script>'

# The patterns cover classes of leak - sibling repositories of the public
# account, personal path shapes, the private companion checkouts - so this
# file stays publishable without embedding real hostnames or private
# repository literals.
PRIVATE_PATTERNS = (
    r"musetee[/](?!(?:musehive|muse-swarm)(?:[^a-z0-9-]|$))",  # only public Muse repos
    r"agent[-_]?memory",                              # private notes repository
    r"agent[-_]?console[-_]?dev",                     # private companion repository
    r"museos[-_]?config",                             # private machine-config repository
    r"/home/[^/\s'\"]+/(?:projects|tools|worktrees)/",  # personal absolute paths
    r"~/(?:projects|worktrees)/",                     # home-relative personal paths
    r"projects[/]tools/",                             # private tools-checkout path
)

# Everything /api/hive's payload may carry - anything else in DEMO_JSON is suspect.
DEMO_KEYS = {"version", "etag", "mode", "observed_at", "collecting", "needs_you",
             "bees", "gate", "quota", "config", "plugins", "coverage", "sources",
             "boards", "projects", "todo", "model_pool", "gpus", "task_status"}
DEMO_JSON_RE = re.compile(r"const DEMO_JSON = (\{.*?\});</script>", re.S)


def scan_hits(blob):
    """Private-repo/path pattern hits in raw bytes — the gate every tracked file passes."""
    return [p for p in PRIVATE_PATTERNS if re.search(p.encode(), blob)]


def leak_scan(text):
    """Publication hits in decoded text: the byte patterns plus this machine's
    hostname and literal home-directory paths."""
    return scan_hits(text.encode()) + [p for p in
        (socket.gethostname().split(".")[0], "/home/", "/Users/") if p and p in text]


def _strings(node):
    """Every string in a decoded JSON tree, keys included."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _strings(k)
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def validate_demo_html(text):
    """The one publication gate for docs/demo/index.html, run by make_demo before
    writing and by DemoSnapshotTest on the checked-in page. Returns the parsed
    DEMO_JSON. Requires: a leak-free page, a parseable DEMO_JSON with mode 'demo'
    and only allowlisted top-level keys, leak-free decoded strings (recursive),
    and the generated observed_at/etag marks still present."""
    if bad := leak_scan(text):
        raise SystemExit(f"demo snapshot carries private content: {bad}")
    m = DEMO_JSON_RE.search(text)
    if not m:
        raise SystemExit("the page carries no `const DEMO_JSON = {...};` block")
    try:
        d = json.loads(m[1])
    except ValueError as e:
        raise SystemExit(f"DEMO_JSON does not parse: {e}")
    if not isinstance(d, dict) or d.get("mode") != "demo":
        raise SystemExit("demo snapshot must keep mode == 'demo'")
    if extra := set(d) - DEMO_KEYS:
        raise SystemExit(f"demo snapshot carries unexpected top-level keys {sorted(extra)}")
    for s in _strings(d):
        if bad := leak_scan(s):
            raise SystemExit(f"demo snapshot carries private content: {bad}")
    if not (d.get("observed_at") and d.get("etag")):
        raise SystemExit("demo snapshot lost its generated observed_at/etag")
    if not d.get("bees"):
        raise SystemExit("demo snapshot carries no bees")
    if any(not b.get("observed_at") for b in d["bees"]):
        raise SystemExit("demo snapshot lost a bee's generated observed_at")
    return d


def fetch_hive(url, deadline_s=15):
    """GET /api/hive until `collecting` drains (every demo lane has landed). Hitting
    the deadline aborts instead of returning a half-collected payload — the previous
    docs/demo/index.html stays in place rather than shipping a permanently stale one."""
    u = urlsplit(url)
    token = parse_qs(u.query)["token"][0]
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 127.0.0.1: never via a proxy
    deadline, d = time.monotonic() + deadline_s, {}
    while time.monotonic() < deadline:
        req = urllib.request.Request(f"http://127.0.0.1:{u.port}/api/hive",
                                     headers={"X-Wizard-Token": token})
        d = json.loads(local.open(req, timeout=5).read())
        if not d.get("collecting"):
            return d
        time.sleep(0.1)
    raise SystemExit("demo collectors never landed: "
                     + ", ".join(d.get("collecting") or ["?"])
                     + " — keeping the previous docs/demo/index.html")


def stop(proc, grace=5):
    """SIGTERM the demo wizard's process group, SIGKILL only if it lingers."""
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=grace)
        return
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5)


def build(payload):
    html = INDEX.read_text(encoding="utf-8")
    if html.count("<script>") != 1 or TITLE not in html:
        raise SystemExit("index.html shape changed; update the injection anchors")
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).replace("</", "<\\/")
    page = html.replace(TITLE, DEMO_TITLE, 1).replace(
        "<script>", f"<script>const DEMO_JSON = {blob};</script>\n<script>", 1)
    if "</body>" not in page:
        raise SystemExit("index.html missing </body> anchor for analytics tag")
    page = page.replace("</body>", f"{PULSE_TAG}\n</body>", 1)
    validate_demo_html(page)
    return page


def main():
    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", XDG_STATE_HOME=td)
        proc = subprocess.Popen([sys.executable, str(REPO / "wizard.py"),
                                 "--demo", "--no-open", "--port", "0"],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, start_new_session=True, env=env)
        try:
            line = proc.stdout.readline()
            if not (m := URL_RE.search(line or "")):
                raise SystemExit(f"wizard never printed its URL: {line.strip()!r}")
            payload = fetch_hive(m[0])
        finally:
            stop(proc)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(build(payload), encoding="utf-8")
    print(f"wrote {OUT.relative_to(REPO)} ({OUT.stat().st_size} bytes, "
          f"{len(payload.get('bees') or [])} bees, mode={payload.get('mode')})")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
