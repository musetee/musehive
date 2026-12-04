"""Boss action queue: one pinned GitHub issue holds the things only the boss can do.

Optional and standalone (stdlib only, talks to GitHub through `gh`). Delete this
file and the queue is gone; the hive then reports the source as unavailable.

Target issue `<owner>/<repo>#<number>`, first one that is set wins:
    --issue                                  command-line flag
    MUSEHIVE_TODO_ISSUE                      environment variable
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/todo   first non-empty, non-# line
                                             (MUSEHIVE_TODO_CONFIG overrides the path)

Body format, one item per line, newest on top:
    - [ ] [<key>] [<YYYY-MM-DD>] (~<N>m) <title> — [打开](https://...)
The duration and the link are optional. Tick the box on GitHub to finish an item.

Four rules keep the issue body short:
    1. newest on top     add puts the item first and dates it today
    2. no corpses        ticked items leave the body for a monthly archive comment
    3. one line per key  adding a known key replaces its line and moves it up
    4. stale fold        unticked items older than --stale-days sit in <details>

    add --key K [--min N] [--url URL] TITLE   upsert one item        (writes)
    sync                                      sweep ticked and stale (writes)
    list [--hive-json]                        active items           (read-only)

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
                     r"(?: \(~(\d{1,5})m\))? (.+)$")
LINK_RE = re.compile(r"\s+—\s+\[打开\]\((https?://[^\s()<>\[\]]+)\)$")
URL_RE = re.compile(r"^https?://[^\s()<>\[\]]+$")
EMPTY_LINE = "_当前暂无待办，全部清空。_"
STALE_MARK = "🧊"
ARCHIVE_HEAD = "## ✅ 已完成归档 ({month})"
ARCHIVE_MARK = "<!-- boss-todo-archive:{month} -->"
ARCHIVE_RE = re.compile(r"^- ✅ \d{4}-\d{2}-\d{2} "
                        r"(\[[^\[\]]+\] \[\d{4}-\d{2}-\d{2}\] .+)$")
STALE_DAYS = 7
MAX_HIVE_ITEMS = 12
MAX_KEY, MAX_TITLE = 40, 200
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
    rest, url = m.group(5), None
    if link := LINK_RE.search(rest):
        rest, url = rest[:link.start()], link.group(1)
    key, title = clean_key(m.group(2)), clean_text(rest)
    if not key or not title:
        return None
    return Item(key, day, title, int(m.group(4)) if m.group(4) else None, url,
                m.group(1) != " ")


def render_item(item):
    mark = "x" if item.done else " "
    mins = f" (~{item.minutes}m)" if item.minutes else ""
    link = f" — [打开]({item.url})" if item.url else ""
    return f"- [{mark}] [{item.key}] [{item.day.isoformat()}]{mins} {item.title}{link}"


def parse_body(body):
    """Issue body → Parsed. Items are read from the active list and from the stale
    <details> block alike; which block an item is shown in follows from its date.
    The lines this module writes around the items are dropped and rebuilt on render."""
    header, items, other, in_header, in_stale = [], [], [], True, False
    for line in str(body or "").splitlines():
        s, item = line.strip(), parse_item(line)
        opens = s.startswith("<details>") and STALE_MARK in s
        closes = in_stale and s == "</details>"
        in_stale = opens or (in_stale and not closes)
        if item or opens or closes or s == EMPTY_LINE:
            in_header = False
            if item:
                items.append(item)
        elif in_header:
            header.append(line.rstrip())
        elif line.strip():
            other.append(line.rstrip())
    while header and not header[-1]:
        header.pop()
    return Parsed(tuple(header), tuple(items), tuple(other))


def upsert_item(parsed, key, title, today, minutes=None, url=None):
    """Rules 1 and 3: the item goes first, dated today; an unticked line with the
    same key is replaced. A ticked one stays, so the sweep still archives it."""
    key, title = check_key(key), clean_text(title)
    if not title:
        raise TodoError("title is empty after cleaning")
    if url is not None and not (url := clean_url(url)):
        raise TodoError("url must be an http(s) link without spaces or brackets")
    if minutes is not None and not 0 < minutes < 100000:
        raise TodoError("min must be a positive number of minutes")
    new = Item(key, today, title, minutes, url)
    rest = tuple(i for i in parsed.items if i.done or i.key != key)
    return replace(parsed, items=(new, *rest))


def sweep(parsed, today, stale_days=STALE_DAYS):
    """Split the items → (active, stale, archived). Ticked items are archived
    (rule 2), a repeated key keeps its newest line, the upper one on a tie
    (rule 3), and unticked items older than `stale_days` are stale (rule 4)."""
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


def sweep_and_render(parsed, today, stale_days=STALE_DAYS):
    """→ (new issue body, archived items). Running it on its own output with the
    same date changes nothing."""
    active, stale, archived = sweep(parsed, today, stale_days)
    blocks = []
    if parsed.header:
        blocks.append("\n".join(parsed.header))
    blocks.append("\n".join(render_item(i) for i in active) if active else EMPTY_LINE)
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
        link = f" — [打开]({item.url})" if item.url else ""
        out.append(f"- ✅ {today.isoformat()} [{item.key}] [{item.day.isoformat()}]"
                   f" {item.title}{link}")
    return out


def archive_id(line):
    """What makes two archive lines the same completion: key, the item's own day
    and title. Not the day it was archived, so a retry on a later day matches."""
    m = ARCHIVE_RE.match(line.rstrip())
    return LINK_RE.sub("", m.group(1)) if m else None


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
    """Active unticked items as hive needs-you cards, newest first, capped."""
    active, _, _ = sweep(parsed, today, stale_days)
    out = []
    for item in active[:MAX_HIVE_ITEMS]:
        meta = [item.key, item.day.isoformat()]
        if item.minutes:
            meta.append(f"~{item.minutes}m")
        out.append({"id": f"todo-{item.key}", "source": "todo", "board": spec,
                    "block_key": item.key, "title": " · ".join(meta),
                    "reason": item.title, "url": item.url or clean_url(issue_url),
                    "observed_at": observed_at})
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
                                 args.min, args.url)
        changed, archived = write_back(run, spec, issue, parsed, today,
                                       args.stale_days)
    print(f"{args.command}: {'updated' if changed else 'no change'}"
          f", archived {archived}", file=out)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="Boss action queue kept in one GitHub issue.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("add", "sync", "list"):
        p = sub.add_parser(name)
        p.add_argument("--issue", help="<owner>/<repo>#<number>")
        p.add_argument("--stale-days", type=int, default=STALE_DAYS)
        if name == "add":
            p.add_argument("--key", required=True)
            p.add_argument("--min", type=int, help="minutes the boss needs")
            p.add_argument("--url", help="http(s) link opened from the item")
            p.add_argument("title", nargs="+")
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
