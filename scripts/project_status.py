"""Project status overview: one pinned GitHub issue holds a one-line status per project.

Optional and standalone (stdlib only, talks to GitHub through `gh`). Delete this
file and the project-status strip disappears; the hive then reports the source
as unavailable.

Target issue `<owner>/<repo>#<number>`, first one that is set wins:
    --issue                                      command-line flag
    MUSEHIVE_PROJECTS_ISSUE                      environment variable
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/projects   first non-empty, non-# line
                                                 (MUSEHIVE_PROJECTS_CONFIG overrides the path)

Body format, one project per bullet line (order preserved on updates):
    - 🟢 **Project Name** [2026-12-04] One-sentence summary — [打开](https://...)
The date and link are optional when edited by hand on GitHub.

States (emoji or keyword):
    active  (🟢)   normal progress
    review  (🟡)   ready for review / sign-off
    blocked (🔴)   blocked on a gate or dependency
    done    (✅)   milestone complete / wrapped up
    paused  (⚪)   paused / low priority

Commands:
    set <project> [--name NAME] [--state S] [--url URL | --clear-url] [--date YYYY-MM-DD]
        [--tracks-file PATH] [--allow-subtrack] SUMMARY...
            With an optional tracks.tsv (see scripts/tracks_registry.py), a registered
            sub-track may not open its own row; it updates its domain row instead.
    rm <project>
    list [--hive-json] [--demo]

`set` and `rm` hold one local lock file from read to write so concurrent local
agents do not clobber each other:
    ${XDG_STATE_HOME:-~/.local/state}/muse-swarm/project_status.lock
                                                 (MUSEHIVE_PROJECTS_LOCK overrides the path)
The lock does not reach GitHub: concurrent writes from another machine or a manual
edit on GitHub during the single `gh` read-to-write round trip can overwrite each
other, matching `scripts/boss_todo.py`.
"""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import urlsplit

try:
    import fcntl
except ImportError:         # no flock on this platform: writes run unlocked
    fcntl = None

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import tracks_registry  # optional: no module or no tracks.tsv -> no sub-track check
except ImportError:
    tracks_registry = None

SPEC_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+$")
URL_RE = re.compile(r"^https?://[^\s()<>\[\]]+$")
EMPTY_LINE = "_当前暂无项目状态。_"
MAX_PROJECTS = 24
MAX_ID, MAX_NAME, MAX_SUMMARY = 48, 48, 200
GH_TIMEOUT = 15

STATE_EMOJI = {
    "active": "🟢",
    "review": "🟡",
    "blocked": "🔴",
    "done": "✅",
    "paused": "⚪",
}
STATES = tuple(STATE_EMOJI)
STATE_ALIASES = {
    "🟢": "active", "active": "active", "working": "active", "running": "active", "green": "active",
    "🟡": "review", "review": "review", "waiting": "review", "pending": "review", "amber": "review", "yellow": "review",
    "🔴": "blocked", "blocked": "blocked", "alert": "blocked", "red": "blocked",
    "✅": "done", "done": "done", "complete": "done", "completed": "done", "shipped": "done",
    "⚪": "paused", "paused": "paused", "idle": "paused", "hold": "paused", "gray": "paused", "grey": "paused",
}

STATE_TOKENS = "|".join(re.escape(k) for k in sorted(STATE_ALIASES, key=len, reverse=True))
ITEM_RE = re.compile(
    rf"^\s*[-*]\s+(?:\[({STATE_TOKENS})\]|({STATE_TOKENS}))\s+\*\*([^*]+?)\*\*"
    r"(?:\s+\[(\d{4}-\d{2}-\d{2})\])?(?:\s*[:：—-]\s*|\s+)(.+)$",
    re.IGNORECASE,
)
MD_LINK_RE = re.compile(r"\s+[—–-]\s+\[[^\[\]]+\]\((https?://[^\s()<>\[\]]+)\)\s*$")
BARE_LINK_RE = re.compile(r"\s+[—–-]\s+(https?://[^\s()<>\[\]]+)\s*$")

DEMO_PROJECTS = (
    {"id": "atlas-recon", "name": "Atlas Recon", "state": "active",
     "summary": "Batch 04 converged at +1.4 dB PSNR; external validation queued.",
     "updated_at": "2026-12-04", "url": "https://example.invalid/demo/atlas/pull/12"},
    {"id": "drift-eval", "name": "Drift Eval", "state": "review",
     "summary": "6-arm benchmark table merged into PR #19, ready for sign-off.",
     "updated_at": "2026-12-04", "url": "https://example.invalid/demo/drift/pull/19"},
    {"id": "patch-synth", "name": "Patch Synth", "state": "blocked",
     "summary": "Awaiting hold-out split decision before locking final evaluation.",
     "updated_at": "2026-12-03", "url": "https://example.invalid/demo/patch/issues/7"},
    {"id": "pulse-lite", "name": "Pulse Lite", "state": "done",
     "summary": "v1.2 zero-dependency telemetry panel shipped and verified.",
     "updated_at": "2026-12-02", "url": "https://example.invalid/demo/pulse/releases/v1.2"},
)
DEMO_ISSUE_URL = "https://example.invalid/demo/projects/issues/1"


class ProjectStatusError(Exception):
    """A failure the command line reports in one concise line."""


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    state: str
    summary: str
    updated_at: str = ""
    url: str | None = None
    raw_line: str | None = None


@dataclass(frozen=True)
class Parsed:
    header: tuple = ()
    projects: tuple = ()
    other: tuple = ()
    duplicates: tuple = ()


# ---------- pure text functions ------------------------------------------------

def clean_text(text, limit=MAX_SUMMARY):
    """One line without control characters, capped at `limit`."""
    flat = "".join(" " if unicodedata.category(c) == "Cc" else c
                   for c in str(text or ""))
    return " ".join(flat.split())[:limit].strip()


def clean_url(text):
    """An absolute http(s) link without embedded credentials, safe in markdown/href, else None."""
    url = str(text or "").strip()
    if not (URL_RE.fullmatch(url) and clean_text(url, 2000) == url):
        return None
    try:
        u = urlsplit(url)
    except ValueError:
        return None
    if not u.hostname or u.username is not None or u.password is not None or "@" in u.netloc:
        return None
    return url


def normalize_state(value):
    raw = clean_text(value, 24).lower()
    return STATE_ALIASES.get(raw) or STATE_ALIASES.get(str(value or "").strip())


def slugify(text):
    """Canonical project id used to match updates regardless of case/spacing."""
    s = clean_text(text, MAX_NAME * 2).lower()
    s = re.sub(r"[\s/_·:]+", "-", s)
    s = re.sub(r"[^\w-]+", "", s, flags=re.UNICODE)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:MAX_ID]


def clean_name(text):
    """Display name without markdown bold delimiters or line breaks."""
    return clean_text(str(text or "").replace("*", ""), MAX_NAME)


def check_date(value):
    s = clean_text(value, 16)
    try:
        return date.fromisoformat(s).isoformat()
    except ValueError:
        raise ProjectStatusError("date must be YYYY-MM-DD") from None


def parse_line(line):
    """One markdown bullet → Project, or None when the line is not a project row."""
    m = ITEM_RE.match(line.rstrip())
    if not m:
        return None
    state = normalize_state(m.group(1) or m.group(2))
    name = clean_name(m.group(3))
    pid = slugify(name)
    if not state or not name or not pid:
        return None
    updated_at = ""
    if m.group(4):
        try:
            updated_at = date.fromisoformat(m.group(4)).isoformat()
        except ValueError:
            return None
    rest, url = m.group(5), None
    if link := MD_LINK_RE.search(rest):
        rest, url = rest[:link.start()], clean_url(link.group(1))
    elif link := BARE_LINK_RE.search(rest):
        rest, url = rest[:link.start()], clean_url(link.group(1))
    summary = clean_text(rest, MAX_SUMMARY)
    if not summary:
        return None
    return Project(pid, name, state, summary, updated_at, url, raw_line=line.rstrip())


def render_project(proj):
    if proj.raw_line is not None:
        return proj.raw_line
    emoji = STATE_EMOJI.get(proj.state, STATE_EMOJI["active"])
    day = f" [{proj.updated_at}]" if proj.updated_at else ""
    link = f" — [打开]({proj.url})" if proj.url else ""
    return f"- {emoji} **{proj.name}**{day} {proj.summary}{link}"


def parse_body(body):
    """Issue body → Parsed. Preserves header above and unrecognized notes below.
    Keeps colliding project slugs in `duplicates` so read-only listing stays unique
    while writes refuse to drop a hand-edited row silently."""
    header, projects, other, duplicates, in_header = [], [], [], [], True
    seen = {}
    for line in str(body or "").splitlines():
        s, proj = line.strip(), parse_line(line)
        if proj or s == EMPTY_LINE:
            in_header = False
            if proj:
                if proj.id in seen:
                    duplicates.append((proj.id, seen[proj.id], proj.name))
                else:
                    seen[proj.id] = proj.name
                    projects.append(proj)
        elif in_header:
            header.append(line.rstrip())
        elif s:
            other.append(line.rstrip())
    while header and not header[-1]:
        header.pop()
    return Parsed(tuple(header), tuple(projects), tuple(other), tuple(duplicates))


def check_no_duplicates(parsed):
    if parsed.duplicates:
        pid, first, second = parsed.duplicates[0]
        raise ProjectStatusError(
            f"duplicate project id '{pid}' ('{first}' and '{second}'); "
            "rename or remove one on GitHub before writing")


def render_body(parsed):
    blocks = []
    if parsed.header:
        blocks.append("\n".join(parsed.header))
    blocks.append("\n".join(render_project(p) for p in parsed.projects)
                  if parsed.projects else EMPTY_LINE)
    if parsed.other:
        blocks.append("\n".join(parsed.other))
    return "\n\n".join(blocks) + "\n"


def upsert_project(parsed, query, summary, today, *, name=None, state=None,
                   url=None, clear_url=False):
    """Update an existing project in place (preserving order) or append a new one."""
    check_no_duplicates(parsed)
    qid = slugify(query)
    if not qid:
        raise ProjectStatusError("project name/id is empty")
    summary_clean = clean_text(summary, MAX_SUMMARY)
    if not summary_clean:
        raise ProjectStatusError("summary is empty after cleaning")
    norm_state = None
    if state is not None:
        norm_state = normalize_state(state)
        if not norm_state:
            raise ProjectStatusError(
                f"state must be one of: {', '.join(STATES)}")
    if clear_url and url is not None:
        raise ProjectStatusError("cannot combine --url and --clear-url")
    if url is not None:
        url = clean_url(url)
        if not url:
            raise ProjectStatusError(
                "url must be an http(s) link without spaces or brackets")

    day_str = today.isoformat() if isinstance(today, date) else check_date(today)
    existing_idx = next((i for i, p in enumerate(parsed.projects) if p.id == qid), None)
    if existing_idx is not None:
        old = parsed.projects[existing_idx]
        new_name = clean_name(name) if name is not None else old.name
        if not new_name or not slugify(new_name):
            raise ProjectStatusError("project display name is empty")
        new_id = slugify(new_name)
        if any(p.id == new_id and i != existing_idx
               for i, p in enumerate(parsed.projects)):
            raise ProjectStatusError(f"project '{new_name}' collides with an existing entry")
        new_url = None if clear_url else (url if url is not None else old.url)
        updated = Project(new_id, new_name, norm_state or old.state,
                          summary_clean, day_str, new_url)
        items = list(parsed.projects)
        items[existing_idx] = updated
        return replace(parsed, projects=tuple(items))

    new_name = clean_name(name if name is not None else query)
    new_id = slugify(new_name)
    if not new_name or not new_id:
        raise ProjectStatusError("project display name is empty")
    if any(p.id == new_id for p in parsed.projects):
        raise ProjectStatusError(f"project '{new_name}' collides with an existing entry")
    if len(parsed.projects) >= MAX_PROJECTS:
        raise ProjectStatusError(f"at most {MAX_PROJECTS} projects are supported")
    created = Project(new_id, new_name, norm_state or "active",
                      summary_clean, day_str, None if clear_url else url)
    return replace(parsed, projects=(*parsed.projects, created))


def check_not_subtrack(parsed, query, registry):
    """Refuse to open a new overview row for a registered sub-track (its domain owns the row)."""
    pid = slugify(query)
    domain = registry.domain_for(pid) if registry is not None else None
    if not domain or domain == pid or any(p.id == pid for p in parsed.projects):
        return
    row = next((p.name for p in parsed.projects if p.id == domain or p.id.startswith(domain + "-")
                or p.name.lower().startswith(domain)), None)
    hint = f"update its domain row (e.g. '{row}')" if row else f"update the '{domain}' domain row"
    raise ProjectStatusError(
        f"'{query}' is a sub-track of domain '{domain}' in {registry.path}; "
        f"{hint} instead, or pass --allow-subtrack")


def remove_project(parsed, query):
    check_no_duplicates(parsed)
    qid = slugify(query)
    if not qid:
        raise ProjectStatusError("project name/id is empty")
    kept = tuple(p for p in parsed.projects if p.id != qid)
    if len(kept) == len(parsed.projects):
        raise ProjectStatusError(f"project '{query}' not found")
    return replace(parsed, projects=kept)


def hive_projects(parsed):
    return [{"id": p.id, "name": p.name, "state": p.state,
             "summary": p.summary, "updated_at": p.updated_at, "url": p.url}
            for p in parsed.projects[:MAX_PROJECTS]]


# ---------- configuration ------------------------------------------------------

def config_path(env):
    if hook := env.get("MUSEHIVE_PROJECTS_CONFIG", "").strip():
        return Path(hook).expanduser()
    base = env.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / "swarm-hive" / "projects"


def resolve_spec(flag=None, env=None):
    """The target `<owner>/<repo>#<number>`, or None when unset or malformed."""
    env = os.environ if env is None else env
    raw = (flag or "").strip() or env.get("MUSEHIVE_PROJECTS_ISSUE", "").strip()
    if not raw:
        try:
            lines = config_path(env).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        raw = next((s for ln in lines
                    if (s := ln.strip()) and not s.startswith("#")), "")
    return raw if SPEC_RE.fullmatch(raw) else None


def lock_path(env):
    if hook := env.get("MUSEHIVE_PROJECTS_LOCK", "").strip():
        return Path(hook).expanduser()
    base = env.get("XDG_STATE_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".local/state"
    return root / "muse-swarm" / "project_status.lock"


@contextmanager
def write_lock(env=None):
    if fcntl is None:
        yield
        return
    path = lock_path(os.environ if env is None else env)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
    except OSError as e:
        raise ProjectStatusError(
            f"cannot open the lock file {path}: {e.strerror}") from None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as e:
            raise ProjectStatusError(
                f"cannot lock {path}: {e.strerror}") from None
        yield


# ---------- gh -----------------------------------------------------------------

def gh(argv, stdin=None):
    try:
        proc = subprocess.run(
            ["gh", *argv], input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=GH_TIMEOUT,
            **({} if stdin is not None else {"stdin": subprocess.DEVNULL}))
    except FileNotFoundError:
        raise ProjectStatusError("gh is not installed") from None
    except subprocess.TimeoutExpired:
        raise ProjectStatusError(f"gh did not answer within {GH_TIMEOUT} s") from None
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        raise ProjectStatusError(f"gh exit {proc.returncode}: {clean_text(tail[0], 160)}")
    return proc.stdout


def split_spec(spec):
    repo, number = spec.split("#")
    return repo, number


def fetch_issue(run, spec):
    repo, number = split_spec(spec)
    out = run(["issue", "view", number, "--repo", repo,
               "--json", "body,url,state,title"])
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ProjectStatusError("gh issue view did not return a JSON object")
    return data


def write_body(run, spec, issue, parsed):
    body = render_body(parsed)
    old = "\n".join(str(issue.get("body") or "").splitlines()).strip()
    if body.strip() == old:
        return False
    repo, number = split_spec(spec)
    run(["issue", "edit", number, "--repo", repo, "--body-file", "-"], body)
    return True


# ---------- command line -------------------------------------------------------

def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def cmd_list(args, spec, run, out):
    hive = args.hive_json
    observed = now_iso()
    if args.demo:
        payload = {"status": "ok", "configured": True, "source": "demo",
                   "issue_url": DEMO_ISSUE_URL,
                   "projects": [dict(p) for p in DEMO_PROJECTS],
                   "observed_at": observed}
        if hive:
            print(json.dumps(payload, ensure_ascii=False), file=out)
        else:
            for p in payload["projects"]:
                print(f"{STATE_EMOJI[p['state']]} {p['name']} [{p['updated_at']}] {p['summary']}", file=out)
        return 0
    if spec is None:
        if not hive:
            raise ProjectStatusError(
                "no target issue: pass --issue, set MUSEHIVE_PROJECTS_ISSUE "
                "or write <owner>/<repo>#<number> into the config file")
        print(json.dumps({"status": "unavailable", "configured": False,
                          "projects": [], "observed_at": observed}), file=out)
        return 0
    try:
        issue = fetch_issue(run, spec)
    except ProjectStatusError as e:
        if not hive:
            raise
        print(json.dumps({"status": "error", "configured": True, "projects": [],
                          "reason": str(e), "observed_at": observed},
                         ensure_ascii=False), file=out)
        return 1
    is_open = str(issue.get("state") or "").upper() == "OPEN"
    projects = hive_projects(parse_body(issue.get("body"))) if is_open else []
    issue_url = clean_url(issue.get("url")) if is_open else None
    if hive:
        print(json.dumps({"status": "ok", "configured": True, "source": "issue",
                          "issue_url": issue_url, "projects": projects,
                          "observed_at": observed}, ensure_ascii=False), file=out)
    else:
        for p in projects:
            emoji = STATE_EMOJI.get(p["state"], "🟢")
            day = f" [{p['updated_at']}]" if p["updated_at"] else ""
            print(f"{emoji} {p['name']}{day} {p['summary']}", file=out)
    return 0


def cmd_write(args, spec, run, today, out, env=None):
    if spec is None:
        raise ProjectStatusError(
            "no target issue: pass --issue, set MUSEHIVE_PROJECTS_ISSUE "
            "or write <owner>/<repo>#<number> into the config file")
    with write_lock(env):
        issue = fetch_issue(run, spec)
        if str(issue.get("state") or "").upper() != "OPEN":
            raise ProjectStatusError("the target issue is not open")
        parsed = parse_body(issue.get("body"))
        if args.command == "set":
            if tracks_registry and not args.allow_subtrack:
                check_not_subtrack(parsed, args.project,
                                   tracks_registry.load_tracks(args.tracks_file, env=env))
            day = check_date(args.date) if args.date else today
            parsed = upsert_project(
                parsed, args.project, " ".join(args.summary), day,
                name=args.name, state=args.state, url=args.url,
                clear_url=args.clear_url)
        else:
            parsed = remove_project(parsed, args.project)
        changed = write_body(run, spec, issue, parsed)
    print(f"{args.command}: {'updated' if changed else 'no change'}", file=out)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="One-line project status overview kept in one GitHub issue.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_set = sub.add_parser("set", help="upsert one project's status line")
    p_set.add_argument("--issue", help="<owner>/<repo>#<number>")
    p_set.add_argument("--name", help="display name for the project")
    p_set.add_argument("--state", help=f"status ({', '.join(STATES)})")
    p_set.add_argument("--url", help="http(s) link to latest report/PR/repo")
    p_set.add_argument("--clear-url", action="store_true",
                       help="remove the existing link on this project")
    p_set.add_argument("--date", help="override date (YYYY-MM-DD)")
    p_set.add_argument("--tracks-file", help='tracks.tsv for the sub-track check ("" disables)')
    p_set.add_argument("--allow-subtrack", action="store_true",
                       help="allow a registered sub-track to get its own row")
    p_set.add_argument("project", help="project id or name")
    p_set.add_argument("summary", nargs="+", help="one-sentence status summary")

    p_rm = sub.add_parser("rm", help="remove a project from the overview")
    p_rm.add_argument("--issue", help="<owner>/<repo>#<number>")
    p_rm.add_argument("project", help="project id or name")

    p_list = sub.add_parser("list", help="list project statuses (read-only)")
    p_list.add_argument("--issue", help="<owner>/<repo>#<number>")
    p_list.add_argument("--hive-json", action="store_true",
                        help="print hive project-status payload as JSON")
    p_list.add_argument("--demo", action="store_true",
                        help="print built-in public demo projects without calling gh")
    return parser


def main(argv=None, run=gh, env=None, today=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    args = build_parser().parse_args(argv)
    today = today or date.today()
    try:
        spec = None if getattr(args, "demo", False) else resolve_spec(args.issue, env)
        if args.command == "list":
            return cmd_list(args, spec, run, out)
        return cmd_write(args, spec, run, today, out, env)
    except ProjectStatusError as e:
        print(f"project_status: {e}", file=err)
        return 2


if __name__ == "__main__":
    sys.exit(main())
