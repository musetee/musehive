"""Read-only, allowlisted view of session JSON. Never imports or runs MuseOS tools."""
import json
import os
import stat
from pathlib import Path

STATES = {"working", "waiting", "sleeping", "launching", "launched", "blocked",
          "stopped", "exited", "lost", "unknown"}


def short(value, fallback="", limit=160):
    return value[:limit] if isinstance(value, str) and value.strip() else fallback


def member(record):
    if not isinstance(record, dict):
        raise ValueError("each session must be a JSON object")
    name = short(record.get("name"), short(record.get("token")))
    if not name:
        raise ValueError("each session needs a name or token")
    live = record.get("live")
    status = live.get("status", record.get("status")) if isinstance(live, dict) else record.get("status")
    return {"name": name, "role": short(record.get("role"), "session"),
            "model": short(record.get("model"), "Model not reported"),
            "kind": short(record.get("kind"), "Agent"),
            "status": status if isinstance(status, str) and status in STATES else "unknown",
            "updated_at": short(record.get("updated_at"))}


def demo_members():
    names = ["coordinator", "ablation-runner", "math-architect", "monitor",
             "shepherd", "sota-scout", "verifier"]
    models = ["Gemini · demo", "Claude · demo", "Codex · demo"]
    return [member({"name": name, "role": "coordinator" if i == 0 else "worker",
                    "model": models[i % len(models)],
                    "status": "waiting" if i in (3, 5) else "working"})
            for i, name in enumerate(names)]


def _read_records(path):
    """The parsed session objects of a file or directory; raises on any problem."""
    paths = sorted(p for p in path.iterdir() if p.suffix == ".json") \
        if stat.S_ISDIR(path.stat().st_mode) else [path]
    if len(paths) > 200:
        raise ValueError("source exceeds 200 session files")
    records = []
    for item in paths:
        with item.open("rb") as stream:
            raw = stream.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError("session file exceeds 1 MiB")
        rows = json.loads(raw)
        records.extend(rows if isinstance(rows, list) else [rows])
        if len(records) > 200:
            raise ValueError("source exceeds 200 sessions")
    return records


def sessions_path(source=None):
    """Where session JSON is read from: the explicit source, else the my-rules records dir."""
    xdg_state = os.environ.get("XDG_STATE_HOME", "")
    return Path(source).expanduser() if source else Path(
        xdg_state if os.path.isabs(xdg_state) else Path.home() / ".local/state"
    ) / "my-rules/sessions"


def session_records(source=None):
    """(raw session dicts, mode) for the live hive; mode 'empty' only for a missing
    default directory. Raises OSError/ValueError/UnicodeError on a broken source."""
    try:
        return _read_records(sessions_path(source)), "snapshot"
    except FileNotFoundError:
        if source is not None:
            raise
        return [], "empty"


def snapshot(source=None, demo=False):
    if demo:
        return {"members": demo_members(), "mode": "demo", "source": "Illustrative data",
                "note": "Demo swarm — not connected to your agents."}
    # Only an operator-supplied file/directory is read. No repo crawling or CLI calls.
    # Reject partial/broken snapshots instead of silently replacing real agents with demos.
    try:
        records, mode = session_records(source)
        if mode == "empty":
            return {"members": [], "mode": "empty", "source": "Local session records",
                    "note": "No session records found. Start a my-rules session, then refresh."}
        return {"members": [member(r) for r in records], "mode": "snapshot",
                "source": "Session JSON snapshot", "note":
                "Read-only snapshot, not a live heartbeat. Launched does not mean working; "
                "roles and models appear only when reported by the source."}
    except (OSError, ValueError, UnicodeError):
        # Do not leak paths, raw records, prompts or command arguments in API errors.
        return {"members": [], "mode": "error", "source": "Session JSON snapshot",
                "note": "Cannot read session source. Check its JSON format and permissions; "
                "no demo data has been substituted."}
