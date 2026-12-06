"""Boss action queue: one pinned GitHub issue holds the things only the boss can do.

Optional and standalone (stdlib only, talks to GitHub through `gh`). Delete this
file and the queue is gone; the hive then reports the source as unavailable.

Target issue `<owner>/<repo>#<number>`, first one that is set wins:
    --issue                                  command-line flag
    MUSEHIVE_TODO_ISSUE                      environment variable
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/todo   first non-empty, non-# line
                                             (MUSEHIVE_TODO_CONFIG overrides the path)

Body format, one item per line, newest on top (grouped by cognitive bucket when
any active item sets `--kind`):
    - [ ] [<key>] [<YYYY-MM-DD>] [@<project>] (~<N>m) <title> — [打开](https://...)
The project, duration and link are optional. Tick the box on GitHub to finish an item.

Five rules keep the issue body short:
    1. newest on top     add puts the item first and dates it today
    2. no corpses        ticked/retired items leave the body for a monthly archive comment
    3. one line per key  adding a known key replaces its line and moves it up
    4. write-new retire  --supersedes retires old stage keys cleanly into the archive
    5. stale fold        unticked items older than --stale-days sit in <details>

    add --key K [--project P] [--kind unblock|external|review]
        [--supersedes K1,K2] [--min N] [--url URL] TITLE   upsert one item (writes)
    retire --key K [--key K2] [--reason TEXT]              retire items    (writes)
    sync                                                   sweep ticked/stale (writes)
    list [--hive-json]                                     active items    (read-only)

add and sync hold one lock file on this machine from their read to their write,
so local agents take turns instead of overwriting each other:
    ${XDG_STATE_HOME:-~/.local/state}/muse-swarm/boss_todo.lock
                                             (MUSEHIVE_TODO_LOCK overrides the path)
The lock does not reach GitHub: a box ticked there between the read and the write
of add/sync is overwritten and has to be ticked again; the window is one `gh`
round trip.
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

try:
    import fcntl
except ImportError:         # no flock on this platform: writes run unlocked
    fcntl = None

SPEC_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#\d+$")
ITEM_RE = re.compile(r"^- \[([ xX])\] \[([^\[\]]+)\] \[(\d{4}-\d{2}-\d{2})\]"
                     r"(?: \[@([^\[\]]+)\])?(?: \(~(\d{1,5})m\))? (.+)$")
LINK_RE = re.compile(r"\s+—\s+\[打开\]\((https?://[^\s()<>\[\]]+)\)$")
URL_RE = re.compile(r"^https?://[^\s()<>\[\]]+$")
EMPTY_LINE = "_当前暂无待办，全部清空。_"
STALE_MARK = "🧊"
KINDS = ("unblock", "external", "review")
KIND_HEADS = {
    "unblock": "### 🔥 解锁 AI · Unblock AI",
    "external": "### ✉️ 外部发信与交付 · External & Delivery",
    "review": "### 🔍 深度审阅与真值 · Deep Review",
}
OTHER_KIND_HEAD = "### 📌 其他待办 · Other"
HEAD_TO_KIND = {v: k for k, v in KIND_HEADS.items()}
ARCHIVE_HEAD = "## ✅ 已完成归档 ({month})"
ARCHIVE_MARK = "<!-- boss-todo-archive:{month} -->"
ARCHIVE_RE = re.compile(r"^- ✅ \d{4}-\d{2}-\d{2} "
                        r"(\[[^\[\]]+\] \[\d{4}-\d{2}-\d{2}\] .+)$")
ARCHIVE_NOTE_RE = re.compile(r"\s+\(↪ [^)\n]*\)$")
STALE_DAYS = 7
MAX_HIVE_ITEMS = 12
MAX_KEY, MAX_PROJECT, MAX_TITLE = 40, 24, 200
GH_TIMEOUT = 15


class TodoError(Exception):
    """A failure the command line reports in one line."""


@dataclass(frozen=True)
class Item:
    key: str
    day: date
    title: str
    minutes: int | None = None
    url: str | None = None
    done: bool = False
    project: str | None = None
    kind: str | None = None
    archive_note: str | None = None


@dataclass(frozen=True)
class Parsed:
    header: tuple = ()      # free text above the list, kept verbatim
    items: tuple = ()       # every item line in body order, ticked or not
    other: tuple = ()       # unrecognised lines below the header, kept verbatim


# ---------- pure text functions ------------------------------------------------

def clean_text(text, limit=MAX_TITLE):
    """One line without control characters, capped at `limit`."""
    flat = "".join(" " if unicodedata.category(c) == "Cc" else c
                   for c in str(text or ""))
    return " ".join(flat.split())[:limit].strip()


def clean_key(text):
    """A key that fits inside `[...]`: no spaces, no brackets. Lenient, for lines
    already in the issue; a new key goes through `check_key`."""
    return re.sub(r"[\s\[\]]+", "-", clean_text(text, 400)).strip("-")[:MAX_KEY]


def check_key(key):
    """A new key, taken as typed or refused: one that cleaning would change could
    land on another item's key, or read back differently from how it was written."""
    key = str(key or "")
    if not key:
        raise TodoError("key is empty")
    if len(key) > MAX_KEY:
        raise TodoError(f"key is longer than {MAX_KEY} characters")
    if clean_key(key) != key:
        raise TodoError("key must not contain whitespace, brackets or control "
                        "characters, nor start or end with '-'")
    return key


def clean_project(text):
    return re.sub(r"[\s\[\]]+", "-", clean_text(text, 200)).strip("-").lower()[:MAX_PROJECT]


def check_project(project):
    project = str(project or "").strip().lower()
    if not project:
        raise TodoError("project is empty")
    if len(project) > MAX_PROJECT:
        raise TodoError(f"project is longer than {MAX_PROJECT} characters")
    if clean_project(project) != project:
        raise TodoError("project must not contain whitespace, brackets or control "
                        "characters, nor start or end with '-'")
    return project


def check_kind(kind):
    kind = str(kind or "").strip().lower()
    if kind not in KINDS:
        raise TodoError(f"kind must be one of: {', '.join(KINDS)}")
    return kind


def split_keys(values):
    """Flatten repeated and/or comma-separated key flags, validating each."""
    out, seen = [], set()
    for raw in values or ():
        for part in str(raw).split(","):
            s = part.strip()
            if not s:
                continue
            k = check_key(s)
            if k not in seen:
                seen.add(k)
                out.append(k)
    return tuple(out)


def clean_url(text):
    """An absolute http(s) link that survives inside a markdown link, else None."""
    url = str(text or "").strip()
    return url if URL_RE.fullmatch(url) and clean_text(url, 2000) == url else None


def parse_item(line):
    """One item line → Item, or None when the line is not an item."""
    m = ITEM_RE.match(line.rstrip())
    if not m:
        return None
    try:
        day = date.fromisoformat(m.group(3))
    except ValueError:
        return None
    rest, url = m.group(6), None
    if link := LINK_RE.search(rest):
        rest, url = rest[:link.start()], link.group(1)
    key, title = clean_key(m.group(2)), clean_text(rest)
    if not key or not title:
        return None
    project = clean_project(m.group(4)) if m.group(4) else None
    return Item(key, day, title, int(m.group(5)) if m.group(5) else None, url,
                m.group(1) != " ", project or None)


def render_item(item):
    mark = "x" if item.done else " "
    proj = f" [@{item.project}]" if item.project else ""
    mins = f" (~{item.minutes}m)" if item.minutes else ""
    link = f" — [打开]({item.url})" if item.url else ""
    return f"- [{mark}] [{item.key}] [{item.day.isoformat()}]{proj}{mins} {item.title}{link}"


def parse_body(body):
    """Issue body → Parsed. Items are read from the active list (grouped or flat)
    and from the stale <details> block alike; which block an item is shown in
    follows from its date and kind. The lines this module writes around the items
    are dropped and rebuilt on render."""
    header, items, other, in_header, in_stale = [], [], [], True, False
    current_kind = None
    for line in str(body or "").splitlines():
        s, item = line.strip(), parse_item(line)
        opens = s.startswith("<details>") and STALE_MARK in s
        closes = in_stale and s == "</details>"
        is_kind_head = (not in_stale) and (s in HEAD_TO_KIND or s == OTHER_KIND_HEAD)
        if opens:
            current_kind = None
        in_stale = opens or (in_stale and not closes)
        if is_kind_head:
            in_header = False
            current_kind = HEAD_TO_KIND.get(s)
        elif item or opens or closes or s == EMPTY_LINE:
            in_header = False
            if item:
                items.append(replace(item, kind=current_kind)
                             if (current_kind and not in_stale) else item)
        elif in_header:
            header.append(line.rstrip())
        elif line.strip():
            other.append(line.rstrip())
    while header and not header[-1]:
        header.pop()
    return Parsed(tuple(header), tuple(items), tuple(other))


def upsert_item(parsed, key, title, today, minutes=None, url=None,
                project=None, kind=None, supersedes=None):
    """Rules 1, 3 and 4: the item goes first, dated today; an unticked line with
    the same key is replaced. Any unticked keys named in `supersedes` are marked
    done with an archive note so `sweep` archives them cleanly."""
    key, title = check_key(key), clean_text(title)
    if not title:
        raise TodoError("title is empty after cleaning")
    if url is not None and not (url := clean_url(url)):
        raise TodoError("url must be an http(s) link without spaces or brackets")
    if minutes is not None and not 0 < minutes < 100000:
        raise TodoError("min must be a positive number of minutes")
    project = check_project(project) if project is not None else None
    kind = check_kind(kind) if kind is not None else None
    sup_keys = set(split_keys(supersedes))
    if key in sup_keys:
        raise TodoError("key cannot supersede itself")
    open_keys = {i.key for i in parsed.items if not i.done}
    if missing := sorted(sup_keys - open_keys):
        raise TodoError(f"superseded key(s) not open: {', '.join(missing)}")
    new = Item(key, today, title, minutes, url, False, project, kind)
    rest = []
    for i in parsed.items:
        if not i.done and i.key == key:
            continue
        if not i.done and i.key in sup_keys:
            rest.append(replace(i, done=True, archive_note=f"superseded by {key}"))
        else:
            rest.append(i)
    return replace(parsed, items=(new, *rest))


def clean_note(text):
    """Archive note kept single-line and free of closing parens for archive_id."""
    return clean_text(str(text or "").replace(")", "]"), 80)


def retire_items(parsed, keys, reason=None):
    """Mark matching unticked keys done so sweep archives them cleanly.
    Refuses unknown or already-closed keys so typos never fail silently."""
    targets = set(split_keys(keys))
    if not targets:
        raise TodoError("at least one --key is required to retire")
    open_keys = {i.key for i in parsed.items if not i.done}
    if missing := sorted(targets - open_keys):
        raise TodoError(f"unknown or already-closed key(s): {', '.join(missing)}")
    note = clean_note(reason) if reason else "retired"
    out, retired = [], 0
    for i in parsed.items:
        if not i.done and i.key in targets:
            out.append(replace(i, done=True, archive_note=note))
            retired += 1
        else:
            out.append(i)
    return replace(parsed, items=tuple(out)), retired


def sweep(parsed, today, stale_days=STALE_DAYS):
    """Split the items → (active, stale, archived). Ticked/retired items are
    archived (rule 2), a repeated key keeps its newest line, the upper one on a
    tie (rule 3), and unticked items older than `stale_days` are stale (rule 5)."""
    active, stale, archived, keep = [], [], [], {}
    for n, item in enumerate(parsed.items):
        if not item.done and (item.key not in keep
                              or item.day > parsed.items[keep[item.key]].day):
            keep[item.key] = n
    for n, item in enumerate(parsed.items):
        if item.done:
            archived.append(item)
        elif keep[item.key] == n:
            old = (today - item.day).days > stale_days
            (stale if old else active).append(item)
    return active, stale, archived


def order_active(active):
    """Bucket order (unblock → external → review → untagged) when any item carries
    a kind; preserves original order within each bucket and for flat lists."""
    if not any(i.kind for i in active):
        return list(active)
    rank = {k: idx for idx, k in enumerate(KINDS)}
    return sorted(active, key=lambda i: rank.get(i.kind, len(KINDS)))


def sweep_and_render(parsed, today, stale_days=STALE_DAYS):
    """→ (new issue body, archived items). Running it on its own output with the
    same date changes nothing."""
    active, stale, archived = sweep(parsed, today, stale_days)
    blocks = []
    if parsed.header:
        blocks.append("\n".join(parsed.header))
    if not active:
        blocks.append(EMPTY_LINE)
    elif any(i.kind for i in active):
        for k in KINDS:
            bucket = [i for i in active if i.kind == k]
            if bucket:
                blocks.append(KIND_HEADS[k] + "\n\n"
                              + "\n".join(render_item(i) for i in bucket))
        untagged = [i for i in active if not i.kind]
        if untagged:
            blocks.append(OTHER_KIND_HEAD + "\n\n"
                          + "\n".join(render_item(i) for i in untagged))
    else:
        blocks.append("\n".join(render_item(i) for i in active))
    if parsed.other:
        blocks.append("\n".join(parsed.other))
    if stale:
        blocks.append(
            f"<details><summary>{STALE_MARK} 超过 {stale_days} 天未动（可忽略或重激活）"
            "</summary>\n\n" + "\n".join(render_item(i) for i in stale)
            + "\n\n</details>")
    return "\n\n".join(blocks) + "\n", archived


def archive_head(today):
    return ARCHIVE_HEAD.format(month=today.strftime("%Y-%m"))


def archive_mark(today):
    """The line that makes a comment this module's archive for the month."""
    return ARCHIVE_MARK.format(month=today.strftime("%Y-%m"))


def archive_lines(archived, today):
    """`- ✅ <day archived> [<key>] [<the item's own day>] <title>`."""
    out = []
    for item in archived:
        note = f" (↪ {item.archive_note})" if item.archive_note else ""
        link = f" — [打开]({item.url})" if item.url else ""
        out.append(f"- ✅ {today.isoformat()} [{item.key}] [{item.day.isoformat()}]"
                   f" {item.title}{note}{link}")
    return out


def archive_id(line):
    """What makes two archive lines the same completion: key, the item's own day
    and title. Strips the trailing link and any `(↪ note)` suffix so ticking and
    retiring (or re-retiring with a new note) never duplicate an archive entry."""
    m = ARCHIVE_RE.match(line.rstrip())
    if not m:
        return None
    core = LINK_RE.sub("", m.group(1))
    return ARCHIVE_NOTE_RE.sub("", core)


def archive_body(existing, archived, today):
    """The monthly archive comment with `archived` on top. Every line already in
    the comment stays as it is, notes written by hand included; a completion
    already listed is not repeated, so a retried run does not double it."""
    head, mark = archive_head(today), archive_mark(today)
    kept = [ln for ln in str(existing or "").splitlines()
            if ln.strip() not in (head, mark)]
    while kept and not kept[0].strip():
        kept.pop(0)
    while kept and not kept[-1].strip():
        kept.pop()
    seen, new = {archive_id(ln) for ln in kept}, []
    for line in archive_lines(archived, today):
        if archive_id(line) not in seen:
            seen.add(archive_id(line))
            new.append(line)
    gap = [""] if new and kept and not kept[0].startswith("- ") else []
    return "\n".join([head, mark, "", *new, *gap, *kept]) + "\n"


def hive_items(parsed, spec, issue_url, today, stale_days, observed_at):
    """Active unticked items as hive needs-you cards, bucket-prioritized, capped."""
    active, _, _ = sweep(parsed, today, stale_days)
    out = []
    for item in order_active(active)[:MAX_HIVE_ITEMS]:
        meta = ([item.project] if item.project else []) + [item.key, item.day.isoformat()]
        if item.minutes:
            meta.append(f"~{item.minutes}m")
        card = {"id": f"todo-{item.key}", "source": "todo", "board": spec,
                "block_key": item.key, "title": " · ".join(meta),
                "reason": item.title, "url": item.url or clean_url(issue_url),
                "observed_at": observed_at}
        if item.project:
            card["project"] = item.project
        if item.kind:
            card["kind"] = item.kind
        out.append(card)
    return out


# ---------- configuration ------------------------------------------------------

def config_path(env):
    if hook := env.get("MUSEHIVE_TODO_CONFIG", "").strip():
        return Path(hook).expanduser()
    base = env.get("XDG_CONFIG_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".config"
    return root / "swarm-hive" / "todo"


def resolve_spec(flag=None, env=None):
    """The target `<owner>/<repo>#<number>`, or None when unset or malformed. The
    first source that is set decides; a malformed one does not fall through."""
    env = os.environ if env is None else env
    raw = (flag or "").strip() or env.get("MUSEHIVE_TODO_ISSUE", "").strip()
    if not raw:
        try:
            lines = config_path(env).read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            lines = []
        raw = next((s for ln in lines
                    if (s := ln.strip()) and not s.startswith("#")), "")
    return raw if SPEC_RE.fullmatch(raw) else None


def lock_path(env):
    if hook := env.get("MUSEHIVE_TODO_LOCK", "").strip():
        return Path(hook).expanduser()
    base = env.get("XDG_STATE_HOME", "").strip()
    root = Path(base) if os.path.isabs(base) else Path.home() / ".local" / "state"
    return root / "muse-swarm" / "boss_todo.lock"


@contextmanager
def write_lock(env=None):
    """One writer at a time on this machine: held from the read to the write, so a
    second add/sync waits and then reads what the first one wrote. The lock goes
    when the file is closed, also when the process dies."""
    if fcntl is None:
        yield
        return
    path = lock_path(os.environ if env is None else env)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "a", encoding="utf-8")
    except OSError as e:
        raise TodoError(f"cannot open the lock file {path}: {e.strerror}") from None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as e:
            raise TodoError(f"cannot lock {path}: {e.strerror}") from None
        yield


# ---------- gh -----------------------------------------------------------------

def gh(argv, stdin=None):
    """Run `gh argv` and return its stdout; any failure becomes a TodoError."""
    try:
        proc = subprocess.run(
            ["gh", *argv], input=stdin, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=GH_TIMEOUT,
            **({} if stdin is not None else {"stdin": subprocess.DEVNULL}))
    except FileNotFoundError:
        raise TodoError("gh is not installed") from None
    except subprocess.TimeoutExpired:
        raise TodoError(f"gh did not answer within {GH_TIMEOUT} s") from None
    if proc.returncode != 0:
        tail = (proc.stderr or "").strip().splitlines()[-1:] or [""]
        raise TodoError(f"gh exit {proc.returncode}: {clean_text(tail[0], 160)}")
    return proc.stdout


def split_spec(spec):
    repo, number = spec.split("#")
    return repo, number


def fetch_issue(run, spec):
    """The one read every command makes."""
    repo, number = split_spec(spec)
    out = run(["issue", "view", number, "--repo", repo,
               "--json", "body,url,state,title"])
    try:
        data = json.loads(out)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise TodoError("gh issue view did not return a JSON object")
    return data


def json_stream(text):
    """Every JSON value in `text`: `gh api --paginate` prints one array per page."""
    dec, pos, out = json.JSONDecoder(), 0, []
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        value, pos = dec.raw_decode(text, pos)
        out.append(value)
    return out


def write_archive(run, spec, archived, today):
    """Rule 2: add to this month's archive comment, creating it when missing. Only
    a comment carrying the month's marker line is ever edited; one that merely
    looks like an archive is somebody else's and is left alone."""
    repo, number = split_spec(spec)
    mark = archive_mark(today)
    try:
        pages = json_stream(run(["api", "--paginate",
                                 f"repos/{repo}/issues/{number}/comments"]))
    except ValueError:
        raise TodoError("gh api did not return JSON for the issue comments") from None
    hit = next((c for page in pages if isinstance(page, list) for c in page
                if isinstance(c, dict) and isinstance(c.get("id"), int)
                and mark in map(str.strip, str(c.get("body") or "").splitlines())),
               None)
    if hit:
        body = archive_body(hit.get("body"), archived, today)
        run(["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{hit['id']}",
             "--input", "-"], json.dumps({"body": body}))
    else:
        run(["issue", "comment", number, "--repo", repo, "--body-file", "-"],
            archive_body("", archived, today))


def write_back(run, spec, issue, parsed, today, stale_days):
    """Shared tail of add and sync → (changed, archived count). The archive is
    written before the body: a failure in between repeats a line, never loses one."""
    body, archived = sweep_and_render(parsed, today, stale_days)
    old = "\n".join(str(issue.get("body") or "").splitlines()).strip()
    if body.strip() == old and not archived:
        return False, 0
    if archived:
        write_archive(run, spec, archived, today)
    repo, number = split_spec(spec)
    run(["issue", "edit", number, "--repo", repo, "--body-file", "-"], body)
    return True, len(archived)


# ---------- command line -------------------------------------------------------

def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def cmd_list(args, spec, run, today, out):
    hive = args.hive_json
    if spec is None:
        if not hive:
            raise TodoError("no target issue: pass --issue, set MUSEHIVE_TODO_ISSUE "
                            "or write <owner>/<repo>#<number> into the config file")
        print(json.dumps({"status": "unavailable", "configured": False,
                          "count": 0, "url": None,
                          "needs_you": [], "observed_at": now_iso()}), file=out)
        return 0
    try:
        issue = fetch_issue(run, spec)
    except TodoError as e:
        if not hive:
            raise
        # Non-zero exit: the hive keeps its last good list instead of an empty one.
        print(json.dumps({"status": "error", "configured": True,
                          "count": 0, "url": None, "needs_you": [],
                          "reason": str(e), "observed_at": now_iso()},
                         ensure_ascii=False), file=out)
        return 1
    observed = now_iso()
    is_open = str(issue.get("state") or "").upper() == "OPEN"
    parsed = parse_body(issue.get("body")) if is_open else None
    active = sweep(parsed, today, args.stale_days)[0] if parsed else []
    issue_url = clean_url(issue.get("url")) if is_open else None
    needs = hive_items(parsed, spec, issue_url, today,
                       args.stale_days, observed) if parsed else []
    if hive:
        print(json.dumps({"status": "ok", "configured": True,
                          "count": len(active), "url": issue_url,
                          "needs_you": needs, "observed_at": observed},
                         ensure_ascii=False), file=out)
    else:
        for n in needs:
            print(f"{n['title']} · {n['reason']}", file=out)
    return 0


def cmd_write(args, spec, run, today, out, env=None):
    if spec is None:
        raise TodoError("no target issue: pass --issue, set MUSEHIVE_TODO_ISSUE "
                        "or write <owner>/<repo>#<number> into the config file")
    with write_lock(env):
        issue = fetch_issue(run, spec)
        if str(issue.get("state") or "").upper() != "OPEN":
            raise TodoError("the target issue is not open")
        parsed = parse_body(issue.get("body"))
        if args.command == "add":
            parsed = upsert_item(parsed, args.key, " ".join(args.title), today,
                                 args.min, args.url, args.project, args.kind,
                                 args.supersedes)
        elif args.command == "retire":
            parsed, _ = retire_items(parsed, args.key, args.reason)
        changed, archived = write_back(run, spec, issue, parsed, today,
                                       args.stale_days)
    print(f"{args.command}: {'updated' if changed else 'no change'}"
          f", archived {archived}", file=out)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="Boss action queue kept in one GitHub issue.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "retire", "sync", "list"):
        p = sub.add_parser(name)
        p.add_argument("--issue", help="<owner>/<repo>#<number>")
        p.add_argument("--stale-days", type=int, default=STALE_DAYS)
        if name == "add":
            p.add_argument("--key", required=True)
            p.add_argument("--project", help="domain/project slug (e.g. alpha, beta)")
            p.add_argument("--kind", choices=KINDS,
                           help="cognitive bucket: unblock | external | review")
            p.add_argument("--supersedes", action="append",
                           help="old key(s) to retire cleanly (repeatable or comma-separated)")
            p.add_argument("--min", type=int, help="minutes the boss needs")
            p.add_argument("--url", help="http(s) link opened from the item")
            p.add_argument("title", nargs="+")
        if name == "retire":
            p.add_argument("--key", action="append", required=True,
                           help="key(s) to retire into the archive (repeatable or comma-separated)")
            p.add_argument("--reason", help="optional short reason stored in archive note")
        if name == "list":
            p.add_argument("--hive-json", action="store_true",
                           help="print hive needs-you cards as JSON")
    return parser


def main(argv=None, run=gh, env=None, today=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    args = build_parser().parse_args(argv)
    today = today or date.today()
    try:
        if args.stale_days < 0:
            raise TodoError("stale-days must not be negative")
        spec = resolve_spec(args.issue, env)
        if args.command == "list":
            return cmd_list(args, spec, run, today, out)
        return cmd_write(args, spec, run, today, out, env)
    except TodoError as e:
        print(f"boss_todo: {e}", file=err)
        return 2


if __name__ == "__main__":
    sys.exit(main())
