#!/usr/bin/env python3
"""board_fold.py: read-only fold of queen swarm boards into block states and needs-you.

One board is one GitHub issue in a private -dev repository: the body carries the plan
(a fenced `planner-dag` JSON block) and state changes are fenced `handoff-event` JSON
blocks inside the comments. This module folds every configured board by the rules in
queen/references/board.md and the handoff ledger fold it points at: comment order is
canonical, `event_id` is deduplicated, the live generation wins, a `blocked` cleared by
a later `working`/`released`/higher-generation claim never stays pinned, an `observed`
fact derives only while `delivered`/`technical-verification` — or closes a holder-less
plan-level `blocked` through `user-answered`/`delivery-merged` — `queen-session`
check-ins fold to the board's `queen`, and `done` is derived, never written.
Everything is read-only.

    python3 board_fold.py            human-readable Chinese summary
    python3 board_fold.py --json     one strict JSON object for other tools

Boards come from:
    SWARM_HIVE_BOARDS                       comma-separated owner/repo#n
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/boards   one owner/repo#n per line,
                                                    # comments and blank lines skipped;
                                                    a relative XDG_CONFIG_HOME is ignored
                                                    per the XDG spec
    --fixture FILE / SWARM_BOARD_FIXTURE    a JSON file with a list of
        {board, url, title, body, comments: [{id, url, author, created_at, body}]}
        objects, optionally {"error": "reason"} to stand in for an unreachable board.
        With a fixture, GitHub is never contacted and fixture boards count as
        configured boards; configured boards absent from the fixture fold as errors.

Live reads use `gh issue view <n> --repo <owner/repo> --json title,url,body,comments,state`,
8 seconds per board and 18 seconds total, killing the process group on timeout; one
unreachable or malformed board marks itself error and leaves the others alone
(partial overall).

Standard library only, Python >= 3.11.
"""

import argparse
import concurrent.futures
import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

BOARD_RE = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")
FENCE_RE = re.compile(r"^```([A-Za-z0-9_-]*)[ \t]*$")
CLOSE_RE = re.compile(r"^```[ \t]*$")
AGENT_MARK = "🤖"
GH_TIMEOUT = 8.0            # per board, well under the 40 s panel limit
TOTAL_DEADLINE = 18.0       # all live board reads together
DONE_FACTS = ("delivery-merged", "delivery-closed", "user-accepted")
CLAIMABLE = ("ready", "released")
OBSERVED_GATE = ("delivered", "technical-verification")
TERMINAL = ("done", "void")
STATE_ZH = {
    "waiting-deps": "等依赖", "ready": "就绪", "claimed": "已认领", "working": "进行中",
    "delivered": "已交付", "blocked": "被卡住", "released": "已释放", "answered": "已回答",
    "technical-verification": "技术验收中", "done": "完成", "void": "作废",
}


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def one_line(text, limit=200):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def clean(text):
    """utf-8 round-trip: lone surrogates and undecodable bytes become '?'.

    Board text arrives from GitHub or a fixture and can carry lone UTF-16
    surrogates (e.g. a "\\ud800" escape); printing one crashes with
    UnicodeEncodeError, so anything heading for output goes through here.
    """
    return str(text).encode("utf-8", "replace").decode("utf-8")


def scrub(obj):
    """clean() every string in a JSON-ish structure (dicts, lists, strs)."""
    if isinstance(obj, str):
        return clean(obj)
    if isinstance(obj, dict):
        return {clean(k) if isinstance(k, str) else k: scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    return obj


# ---------- board list ---------------------------------------------------------

def config_home():
    """XDG config dir; a relative XDG_CONFIG_HOME is ignored, as the XDG spec says."""
    xdg = os.environ.get("XDG_CONFIG_HOME", "")
    if xdg and os.path.isabs(xdg):
        return Path(xdg)
    return Path.home() / ".config"


def board_list():
    """Return (boards, problems): SWARM_HIVE_BOARDS plus the swarm-hive/boards file."""
    raw = os.environ.get("SWARM_HIVE_BOARDS", "").split(",")
    try:
        raw += (config_home() / "swarm-hive" / "boards").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        pass
    except OSError as exc:
        return [], [f"读不了看板列表：{type(exc).__name__}"]
    boards, problems = [], []
    for b in raw:
        b = b.strip()
        if not b or b.startswith("#"):
            continue
        if not BOARD_RE.match(b):
            problems.append(f"看板写法不对：{one_line(b, 40)}")
        elif b not in boards:
            boards.append(b)
    return boards, problems


# ---------- fixtures and live reads -------------------------------------------

def read_fixture(path):
    """Return ({board: entry}, problems); entry may carry an "error" to fake an outage."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return None, [f"读不了夹具 {path}：{one_line(exc, 120)}"]
    if not isinstance(data, list):
        return None, [f"夹具 {path} 不是列表"]
    entries, problems = {}, []
    for i, entry in enumerate(data):
        if not isinstance(entry, dict) or not BOARD_RE.match(str(entry.get("board", ""))):
            problems.append(f"夹具第 {i + 1} 项不是合法的看板对象")
            continue
        entries[entry["board"]] = entry
    return entries, problems


def normalize_issue(data):
    """Shape a gh --json title,url,body,comments,state reply into the fixture board shape."""
    comments = []
    for c in data.get("comments") or []:
        if not isinstance(c, dict):
            continue
        author = c.get("author")
        comments.append({
            "id": clean(c.get("id") or ""),
            "url": clean(c.get("url") or ""),
            "author": clean(author.get("login", "") if isinstance(author, dict)
                            else author or ""),
            "created_at": clean(c.get("createdAt") or c.get("created_at") or ""),
            "body": clean(c.get("body") or ""),
        })
    return {"title": clean(data.get("title") or ""), "url": clean(data.get("url") or ""),
            "body": clean(data.get("body") or ""), "comments": comments,
            "state": clean(data.get("state") or "OPEN")}


def kill_group(proc):
    try:
        if hasattr(os, "killpg"):
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except (ProcessLookupError, PermissionError, OSError):
        pass


def fetch_gh(board, timeout):
    """Return (issue dict, error). Own session so a timeout kills gh and its children."""
    repo, _, number = board.partition("#")
    try:
        proc = subprocess.Popen(["gh", "issue", "view", number, "--repo", repo,
                                 "--json", "title,url,body,comments,state"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except FileNotFoundError:
        return None, "没有 gh"
    except OSError as exc:
        return None, f"启动 gh 失败：{one_line(exc, 80)}"
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        proc.communicate()                        # reap and close the pipes cleanly
        return None, f"{timeout:g} 秒内没读完"
    if proc.returncode != 0:
        last = err.decode("utf-8", "replace").strip().splitlines()[-1:]
        return None, f"gh 退出码 {proc.returncode} {one_line(last[0] if last else '', 80)}".rstrip()
    try:
        return normalize_issue(json.loads(out)), ""
    except (UnicodeDecodeError, ValueError):
        return None, "gh 输出不是合法 JSON"


def read_boards(boards, fixture):
    """Fetch every board at once under one deadline; fixture boards skip gh entirely."""
    if fixture is not None:
        out = []
        for board in boards:
            entry = fixture.get(board)
            if entry is None:
                out.append((board, None, "夹具里没有该看板"))
            elif str(entry.get("error") or "").strip():
                out.append((board, None, one_line(entry["error"], 120)))
            else:
                out.append((board, entry, ""))
        return out
    results, end = {}, time.monotonic() + TOTAL_DEADLINE

    def work(board):
        results[board] = fetch_gh(board, min(GH_TIMEOUT,
                                             max(0.1, end - time.monotonic() - 0.5)))

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=4)
    try:
        futures = [pool.submit(work, b) for b in boards]
        concurrent.futures.wait(futures, timeout=max(0.0, end - time.monotonic()))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    return [(b, *(results.get(b, (None, f"{TOTAL_DEADLINE:g} 秒内没读完")))) for b in boards]


# ---------- parsing ------------------------------------------------------------

def fenced_blocks(text):
    """Yield (tag, content) for each ```tag fenced block; the tag may be empty."""
    tag, buf = None, []
    for line in str(text).splitlines():
        if tag is None:
            m = FENCE_RE.match(line)
            if m:
                tag = m.group(1)
                buf = []
        elif CLOSE_RE.match(line):
            yield tag, "\n".join(buf)
            tag = None
        else:
            buf.append(line)


def json_blocks(text, tag):
    """Parse every fenced `tag` JSON block in text, skipping malformed ones."""
    out = []
    for t, content in fenced_blocks(text):
        if t != tag:
            continue
        try:
            obj = json.loads(content)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def planner_dag(body):
    """The first parseable planner-dag block in the issue body, or None."""
    for dag in json_blocks(body, "planner-dag"):
        if isinstance(dag.get("slots"), list):
            return dag
    return None


def dag_slots(dag):
    """Slot dicts keyed by request_id = <plan_id>-s<key> (or a slot's own request_id)."""
    plan_id = str(dag.get("plan_id") or "")
    slots = {}
    for slot in dag["slots"]:
        if not isinstance(slot, dict):
            continue
        key = str(slot.get("key") or "")
        request_id = str(slot.get("request_id") or (f"{plan_id}-s{key}" if key else ""))
        if not request_id:
            continue
        deps = slot.get("depends_on") or []
        if not isinstance(deps, list):
            raise TypeError(f"slot {request_id} depends_on 不是列表")
        slots[request_id] = {
            "request_id": request_id, "key": key, "title": str(slot.get("title") or ""),
            "repo": str(slot.get("repo") or ""),
            "depends_on": list(deps),
            "risk": str(slot.get("risk") or ""),
        }
    return slots, plan_id


def is_agent(text):
    return str(text).lstrip().startswith(AGENT_MARK)


def events_from(text, comment_url, fallback_at, user):
    """handoff-event dicts in text, tagged with authorship and the comment they sit in."""
    out = []
    for ev in json_blocks(text, "handoff-event"):
        ev = dict(ev)
        ev["_user"] = user
        ev["_comment_url"] = comment_url
        ev["_fallback_at"] = fallback_at
        out.append(ev)
    return out


def is_queen_session(ev):
    """A queen check-in: an observed generation-0 event (board.md) whose
    evidence.fact is queen-session."""
    evd = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
    return (ev.get("type") == "observed" and event_int(ev, "generation") == 0
            and evd.get("fact") == "queen-session")


def norm_comment_url(u):
    """Canonical comment/issue url for the user-answered anti-forgery check:
    trimmed, scheme and host lowercased, query dropped, trailing '/' off the
    path and the fragment. Unparseable input folds to "" (never a match)."""
    try:
        p = urlsplit(str(u).strip())
    except ValueError:
        return ""
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"),
                       "", p.fragment.rstrip("/?")))


# ---------- the fold -----------------------------------------------------------

def event_at(ev):
    return str(ev.get("at") or ev.get("_fallback_at") or "")


def event_int(ev, name):
    v = ev.get(name)
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def apply_claim(st, ev):
    evd = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
    worker = evd.get("worker") if isinstance(evd.get("worker"), dict) else {}
    st.update(state="claimed", live_generation=ev["_gen"], holder=str(ev.get("actor") or ""),
              worktree=str(evd.get("worktree") or "") or None,
              branch=str(evd.get("branch") or "") or None,
              attempt=event_int(evd, "attempt"),
              timeout_min=event_int(evd, "timeout_min"),
              blocked=None)
    st["worker"] = {k: v for k, v in (
        ("kind", worker.get("kind")), ("model", worker.get("model")),
        ("name", worker.get("name")), ("session", worker.get("session")),
        ("pane", worker.get("pane"))) if isinstance(v, str) and v} or None
    st["claim_token"] = str(evd.get("claim_token") or "") or None
    st["corr"] = {}
    for key, value in (("claim_token", evd.get("claim_token")),
                       ("session", evd.get("session") or worker.get("session")),
                       ("pane", evd.get("pane") or worker.get("pane")),
                       ("workspace", evd.get("workspace"))):
        if isinstance(value, str) and value:
            st["corr"][key] = value
    touch(st, ev)


def touch(st, ev):
    st["updated_at"] = event_at(ev) or st.get("updated_at")
    st["comment_url"] = ev.get("_comment_url") or st.get("comment_url")


def mark_blocked(st, ev, evd, eid):
    st["blocked"] = {"reason": str(evd.get("reason") or ""),
                     "gate": str(evd.get("gate") or ""),
                     "at": event_at(ev), "comment_url": ev.get("_comment_url") or "",
                     "event_id": eid}


def fold_events(events, comment_is_user=None, issue_ref=None, plan_level=False):
    """Fold one request_id's events (comment order, deduped) into its current state.

    comment_is_user maps normalized board comment/issue urls to whether their
    author is the user (no 🤖 prefix); issue_ref is the board issue's normalized
    (netloc, path). Both power the anti-forgery check on holder-less
    user-answered close-outs. plan_level (rid == plan_id or rid outside the DAG)
    is the only kind of row whose holder-less blocked may close that way — a
    DAG worker slot must never fold into an unclaimable 'answered'.
    """
    st = {"state": None, "live_generation": 0, "max_generation": 0, "holder": None,
          "deliverable": None, "worker": None, "claim_token": None, "corr": {},
          "worktree": None, "branch": None, "attempt": None, "timeout_min": None,
          "blocked": None, "updated_at": None, "comment_url": None}
    seen = set()
    for ev in events:
        eid = str(ev.get("event_id") or "")
        if eid and eid in seen:
            continue
        if eid:
            seen.add(eid)
        gen = event_int(ev, "generation")
        user = ev["_user"]
        etype = ev.get("type")
        evd = ev.get("evidence") if isinstance(ev.get("evidence"), dict) else {}
        if gen is not None:
            st["max_generation"] = max(st["max_generation"], gen)
            ev["_gen"] = gen
        else:
            ev["_gen"] = None
        live = st["live_generation"]
        # Malformed events and stale agent generations never move state; every
        # agent-written non-claim must stamp exactly live_generation.
        if not isinstance(etype, str) or gen is None:
            continue
        if st["state"] is None:                       # the giver's first event
            st["state"] = etype
            st["live_generation"] = gen
            if etype == "claimed":
                apply_claim(st, ev)
            elif etype == "blocked":                  # malformed record, still surfaced
                mark_blocked(st, ev, evd, eid)
                touch(st, ev)
            else:
                touch(st, ev)
            continue
        if not user and gen != live and etype != "claimed":
            continue                                  # stale or misstamped: inert
        if user:
            pass                                      # user-authored applies regardless
        elif gen < live:
            continue                                  # old generation: inert
        state = st["state"]
        if etype == "claimed":
            if state in TERMINAL and not user:
                continue                              # done/void are terminal for agents
            if not user and gen <= live:
                continue                              # a claim must raise the generation
            if state in CLAIMABLE or user:
                apply_claim(st, ev)
            elif str(evd.get("takeover_from") or "") == (st["holder"] or "\0"):
                apply_claim(st, ev)                   # takeover: applies in any state
            else:
                continue                              # losing claim stays inert
        elif etype == "ready":
            if state == "waiting-deps":
                st["state"] = "ready"
                touch(st, ev)
        elif etype in ("working", "blocked", "delivered", "released"):
            holder_alive = st["holder"] is not None and state not in TERMINAL
            if not user and not holder_alive:
                continue                              # no claim to act on: inert
            if etype == "working":
                st["state"], st["blocked"] = "working", None
            elif etype == "blocked":
                st["state"] = "blocked"
                mark_blocked(st, ev, evd, eid)
            elif etype == "delivered":
                deliverable = str(evd.get("deliverable") or "")
                if not deliverable:
                    continue                          # malformed: inert
                st["state"], st["deliverable"], st["blocked"] = "delivered", deliverable, None
            else:                                     # released
                st["state"], st["holder"], st["blocked"] = "released", None, None
                st["worker"], st["claim_token"], st["corr"] = None, None, {}
            touch(st, ev)
        elif etype == "observed":
            fact, url = str(evd.get("fact") or ""), str(evd.get("url") or "")
            if plan_level and state == "blocked" and st["holder"] is None:
                # A plan-level (holder-less) question: the queen closes it with an
                # observed fact. Claimed worker slots keep the strict rules below.
                if fact == "user-answered":
                    norm = norm_comment_url(evd.get("answered_by") or "")
                    known = (comment_is_user or {}).get(norm)
                    if known is not None:
                        ok = known                   # a real comment: must be the user's
                    else:
                        m = urlsplit(norm)
                        ok = m.scheme in ("http", "https") and bool(m.netloc) and (
                            issue_ref is None or (m.netloc, m.path) != issue_ref)
                    if not ok:
                        continue          # empty, an agent comment or body url, a forged
                                          # same-issue fragment, or no usable pointer
                    st["state"], st["blocked"] = "answered", None
                elif fact == "delivery-merged":
                    u = url.strip()
                    pr = urlsplit(norm_comment_url(u))
                    if pr.scheme not in ("http", "https") \
                            or not re.search(r"/pull/\d+", pr.path) \
                            or (st["deliverable"] and u != st["deliverable"]):
                        continue          # not a merged-PR url, or the wrong deliverable
                    st["state"], st["blocked"] = "done", None
                else:
                    continue
                touch(st, ev)
                continue
            if state in TERMINAL or state not in OBSERVED_GATE:
                continue                              # lands before its gate: inert
            if fact == "technical-verified" and st["deliverable"] and url == st["deliverable"]:
                st["state"], st["blocked"] = "technical-verification", None
            elif fact in DONE_FACTS and (
                    (fact == "user-accepted" and url)
                    or (fact != "user-accepted" and st["deliverable"]
                        and url == st["deliverable"])):
                st["state"], st["blocked"] = "done", None
            else:
                continue
            touch(st, ev)
        elif etype in ("done", "void", "technical-verification"):
            if user:                                  # state events only the user may write
                st["state"] = etype
                st["blocked"] = None
                touch(st, ev)
        # anything else: inert for state, still part of the record
    return st


def infer_slot_key(rid, plan_id):
    """Display key for a request_id: the plan_id itself folds to 计划; else strip
    <plan_id>-s only when what follows is shaped like a slot key — never the -s
    inside an English word ('studio' must not fold to 'tudio')."""
    if plan_id and rid == plan_id:
        return "计划"
    if plan_id and rid.startswith(plan_id + "-s"):
        key = rid[len(plan_id) + 2:]
        if re.fullmatch(r"\d+[A-Za-z]?", key):
            return key
    m = re.search(r"-s(\d+[A-Za-z]?)$", rid)
    if m:
        return m.group(1)
    return "计划" if "plan" in rid.lower() else rid


def dep_request_ids(slot, plan_id):
    """depends_on keys resolved to request_ids, like the board's initial events do."""
    deps = slot.get("depends_on")
    out = []
    for d in deps if isinstance(deps, list) else []:
        d = str(d)
        out.append(d if d.startswith(plan_id + "-") else f"{plan_id}-s{d}")
    return out


def fold_queen(events):
    """The newest queen-session check-in (deduped by event_id) as a queen dict, or None."""
    seen, latest = set(), None
    for ev in events:
        eid = str(ev.get("event_id") or "")
        if eid and eid in seen:
            continue
        if eid:
            seen.add(eid)
        latest = ev
    if latest is None:
        return None
    evd = latest.get("evidence") if isinstance(latest.get("evidence"), dict) else {}
    queen = {}
    for k in ("role", "agent", "model", "machine"):
        v = evd.get(k)
        if isinstance(v, str) and v:
            queen[k] = v
    pid = evd.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        queen["pid"] = pid
    for k in ("session", "pane"):
        v = evd.get(k)
        if isinstance(v, str) and v:
            queen[k] = v
    if event_at(latest):
        queen["at"] = event_at(latest)
    if latest.get("_comment_url"):
        queen["comment_url"] = latest["_comment_url"]
    queen["corr"] = {k: queen[k] for k in ("machine", "pid", "session", "pane") if k in queen}
    return queen


def fold_board(board, issue, observed_at):
    """One board's result dict from its issue dict (body + comments)."""
    repo, _, number = board.partition("#")
    url = str(issue.get("url") or "") or f"https://github.com/{repo}/issues/{number}"
    dag = planner_dag(str(issue.get("body") or ""))
    slots, plan_id = dag_slots(dag) if dag else ({}, "")
    # Event stream: the body first (it is the board's opening record), then the
    # comments in comment order; authorship is the 🤖 prefix, never the login.
    # queen-session check-ins and check-in request_ids ("queen" / *-queen /
    # slot_id "queen") never fold into blocks: check-ins collect separately and
    # surface as the board's queen object.
    events, queen_events, comment_is_user = {}, [], {}
    issue_norm = norm_comment_url(url)
    comment_is_user[issue_norm] = not is_agent(issue.get("body"))
    issue_parts = urlsplit(issue_norm)
    issue_ref = (issue_parts.netloc, issue_parts.path)

    def collect_event(ev):
        if is_queen_session(ev):
            queen_events.append(ev)
            return
        rid = str(ev.get("request_id") or "")
        if not rid or str(ev.get("slot_id") or "") == "queen" \
                or rid == "queen" or rid.endswith("-queen"):
            return                                  # a check-in request_id is never a block
        events.setdefault(rid, []).append(ev)

    for ev in events_from(str(issue.get("body") or ""), url, "", not is_agent(issue.get("body"))):
        collect_event(ev)
    comments = issue.get("comments") or []
    if not isinstance(comments, list):
        raise TypeError(f"comments 不是列表：{type(comments).__name__}")
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        body = str(comment.get("body") or "")
        curl = str(comment.get("url") or "")
        if curl:
            comment_is_user[norm_comment_url(curl)] = not is_agent(body)
        for ev in events_from(body, curl,
                              str(comment.get("created_at") or ""), not is_agent(body)):
            collect_event(ev)
    blocks, needs_you, counts = [], [], {}
    for rid in list(slots) + [r for r in events if r not in slots]:
        slot = slots.get(rid) or {"key": infer_slot_key(rid, plan_id), "title": "", "repo": "",
                                  "depends_on": []}
        st = fold_events(events.get(rid, []), comment_is_user, issue_ref,
                         plan_level=(rid == plan_id or rid not in slots))
        state = st["state"] or ("waiting-deps" if slot.get("depends_on") else "ready")
        block = {"request_id": rid, "key": str(slot.get("key") or ""),
                 "title": str(slot.get("title") or ""), "repo": str(slot.get("repo") or ""),
                 "state": state, "generation": st["live_generation"],
                 "corr": st["corr"]}
        deps = dep_request_ids(slot, plan_id)
        if deps:
            block["deps"] = deps
        if st["holder"]:
            block["queen"] = st["holder"]
        if st["worker"]:
            block["worker"] = dict(st["worker"], source="board")
        for key in ("worktree", "branch", "attempt", "timeout_min", "claim_token"):
            if st[key] is not None:
                block[key] = st[key]
        if st["deliverable"]:
            block["deliverable_url"] = st["deliverable"]
        if st["updated_at"]:
            block["updated_at"] = st["updated_at"]
        if st["comment_url"]:
            block["comment_url"] = st["comment_url"]
        if state == "blocked" and st["blocked"]:
            b = st["blocked"]
            block["blocked_reason"] = b["reason"]
            block["blocked_gate"] = b["gate"]
            block["blocked_at"] = b["at"]
            needs_you.append({
                "id": f"{board}::{b['event_id'] or rid}", "source": "board", "board": board,
                "block_key": block["key"], "title": block["title"], "gate": b["gate"],
                "reason": b["reason"], "url": b["comment_url"] or url,
                "observed_at": observed_at, "generation": st["live_generation"]})
        key = "waiting_deps" if state == "waiting-deps" else state.replace("-", "_")
        counts[key] = counts.get(key, 0) + 1
        blocks.append(block)
    summary = {k: counts.get(k, 0) for k in
               ("total", "done", "working", "blocked", "ready", "waiting_deps", "delivered")}
    summary["total"] = len(blocks)
    for k, v in counts.items():                       # claimed, released, void, ...
        summary.setdefault(k, v)
    out = {"board": board, "url": url, "title": str(issue.get("title") or ""),
           "status": "ok", "reason": "", "observed_at": observed_at,
           "plan_id": plan_id, "summary": summary, "blocks": blocks}
    queen = fold_queen(queen_events)
    if queen:
        out["queen"] = queen
    return out, needs_you


# ---------- collect ------------------------------------------------------------

def error_board(board, reason, observed_at):
    """The error-shaped board dict every unreachable or malformed board folds to."""
    repo, _, number = board.partition("#")
    return {"board": board, "url": f"https://github.com/{repo}/issues/{number}",
            "title": "", "status": "error", "reason": reason,
            "observed_at": observed_at, "plan_id": "", "summary": {}, "blocks": []}


def collect(fixture_path=None):
    observed_at = now_iso()
    boards, problems = board_list()
    fixture_path = fixture_path or os.environ.get("SWARM_BOARD_FIXTURE") or None
    fixture, fproblems = (None, []) if fixture_path is None else read_fixture(fixture_path)
    problems += fproblems
    if fixture:
        for name in fixture:
            if name not in boards:
                boards.append(name)
    configured = bool(boards)
    if fixture is None and fixture_path is not None:
        # a fixture was asked for but could not be read at all
        return {"version": 1, "observed_at": observed_at, "status": "error",
                "configured": configured, "boards": [], "needs_you": [],
                "problems": problems, "reason": "；".join(problems) or "夹具读不了"}
    if not boards:
        return {"version": 1, "observed_at": observed_at,
                "status": "empty", "configured": configured, "boards": [],
                "needs_you": [], "problems": problems}
    results, needs_you, ok_count = [], [], 0
    for board, issue, err in read_boards(boards, fixture):
        if err or issue is None:
            results.append(error_board(board, err, observed_at))
            continue
        if str(issue.get("state", "OPEN")).upper() == "CLOSED":
            continue
        try:
            folded, nyou = fold_board(board, issue, observed_at)
        except Exception as exc:  # noqa: BLE001 - one malformed board must not sink the rest
            results.append(error_board(board, f"{type(exc).__name__}: {one_line(exc, 200)}",
                                       observed_at))
            continue
        ok_count += 1
        needs_you += nyou
        results.append(folded)
    status = "ok" if ok_count == len(results) else "partial" if ok_count else "error"
    out = {"version": 1, "observed_at": observed_at, "status": status,
           "configured": configured, "boards": results, "needs_you": needs_you,
           "problems": problems}
    if status == "error":
        out["reason"] = "；".join(r["reason"] for r in results if r["reason"]) or "全部看板读不了"
    return out


# ---------- text output ----------------------------------------------------------

STATUS_ZH = {"ok": "正常", "partial": "部分", "empty": "没有配置", "error": "出错"}


def render(result):
    lines = [f"看板折叠 · {result['observed_at']} · {STATUS_ZH.get(result['status'], result['status'])}"]
    if result.get("reason"):
        lines.append(f"原因：{result['reason']}")
    for p in result.get("problems") or []:
        lines.append(f"注意：{p}")
    for b in result.get("boards") or []:
        if b["status"] != "ok":
            lines.append(f"\n{b['board']} · 出错 · {b['reason']}")
            continue
        s = b["summary"]
        bits = " · ".join(f"{k} {s[k]}" for k in
                         ("done", "working", "blocked", "ready", "waiting_deps") if s.get(k))
        lines.append(f"\n{b['board']} · {b['title'] or '（无标题）'} · 计划 {b['plan_id'] or '无'}"
                     f" · {s.get('total', 0)} 块" + (f"（{bits}）" if bits else ""))
        q = b.get("queen")
        if isinstance(q, dict):
            who = " ".join(x for x in (q.get("agent"), q.get("model")) if x) \
                or str(q.get("role") or "?")
            extra = "".join(f" · {k} {q[k]}"
                            for k in ("machine", "pid", "session", "pane") if q.get(k))
            lines.append(f"  蜂后 {who}{extra}"
                         + (f" · {one_line(q['at'], 30)}" if q.get("at") else ""))
        if not b["blocks"]:
            lines.append("  看板上没有块")
        for blk in b["blocks"]:
            who = ""
            if blk.get("worker"):
                w = blk["worker"]
                who = "/".join(x for x in (w.get("kind"), w.get("model")) if x)
                who += f" {w.get('name')}" if w.get("name") else ""
            gate = f" · 闸 {blk['blocked_gate']}" if blk.get("blocked_gate") else ""
            why = f" · {one_line(blk['blocked_reason'], 60)}" if blk.get("blocked_reason") else ""
            lines.append(f"  s{blk['key']}  {STATE_ZH.get(blk['state'], blk['state'])}"
                         f"  g{blk['generation']}  {one_line(blk['title'], 40)}"
                         + (f"  {who}" if who else "") + gate + why)
    nyou = result.get("needs_you") or []
    if nyou:
        lines.append(f"\n等你拍板（{len(nyou)}）")
        for n in nyou:
            gate = f" · 闸 {n['gate']}" if n["gate"] else ""
            lines.append(f"  {n['board']} s{n['block_key']}  {one_line(n['title'], 40)}"
                         f"{gate} · {one_line(n['reason'], 60)}")
            lines.append(f"    {n['url']}")
    else:
        lines.append("\n等你拍板（0）")
    return "\n".join(lines)


# ---------- main -----------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="只读折叠蜂后看板：planner-dag + handoff-event → 块状态与「等你拍板」。")
    parser.add_argument("--json", action="store_true", help="输出一个严格的 JSON 对象")
    parser.add_argument("--fixture", metavar="FILE",
                        help="用本地 JSON 夹具代替 GitHub（测试用，绝不调 gh）")
    args = parser.parse_args(argv)
    try:
        result = collect(args.fixture)
    except Exception as exc:  # noqa: BLE001 - the tool must still emit a clean envelope
        result = {"version": 1, "observed_at": now_iso(), "status": "error",
                  "configured": False, "boards": [], "needs_you": [], "problems": [],
                  "reason": f"{type(exc).__name__}: {one_line(exc, 200)}"}
    try:
        if args.json:
            print(json.dumps(scrub(result), ensure_ascii=False, allow_nan=False))
        else:
            print(render(scrub(result)))
    except Exception as exc:  # noqa: BLE001 - invalid encodings must never exit 1
        if args.json:
            print(json.dumps({"version": 1, "observed_at": now_iso(), "status": "error",
                              "configured": bool(result.get("configured")), "boards": [],
                              "needs_you": [], "problems": [],
                              "reason": f"{type(exc).__name__}: {one_line(exc, 200)}"},
                             ensure_ascii=True))
        else:
            print(clean(f"看板折叠 · 输出失败 {type(exc).__name__}: {one_line(exc, 200)}"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
