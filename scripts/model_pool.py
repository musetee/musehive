"""Model pool viewer: which model pools the swarm uses and which it leaves unused.

Optional and standalone (stdlib only). Strictly read-only: it opens one JSON file
and never writes, runs or fetches anything. Delete this file and the card is
gone; the hive then reports the source as unavailable.

The config is shared with the swarm router (muse-swarm `queen/scripts/route.py`)
and accepted or refused by the same rules. Path, first one that is set wins:
    --config <path>                          command-line flag
    MUSEHIVE_MODEL_POOL                      environment variable
    ${XDG_CONFIG_HOME:-~/.config}/swarm-hive/model-pool.json

File format, version 1 (`floors` and `pools` are both optional):
    {"version": 1,
     "floors": {"r5h": 5.0, "r7d": 5.0},
     "pools": [{"id": "claude", "label": "Claude", "vendor": "claude",
                "client": "claude", "family": "claude", "model": "fable",
                "roles": ["worker", "guard", "scout"], "enabled": true,
                "url": "https://claude.ai/settings/usage"}]}
A pool that leaves a field out takes it from the built-in pool with the same id.
`id`, `client`, `family` and each entry of `roles` must be non-empty strings (they
are stripped and lowercased); a floor must be a finite number from 0 to 100.

The built-in public defaults apply in one case only: no path was named by the flag
or the variable, and the default file does not exist. A named path that is missing,
and any file that cannot be opened or is malformed, is status "error" with a short
reason and no pools, never a guess: ignoring it could show pools the user
switched off. Two limits are this viewer's own and tighter than the router's: a
file over 256 KB and a list of more than 24 pools are errors here.

Nothing about where the file lives leaves this script. `source` is one of
"config", "builtin" or "demo", and a reason names a pool by its position and a
field by its name (`pools[0].enabled ...`), never a path, a pool id or any other
value taken from the file.

`url` is where the card's icon links to (the vendor's own usage or billing page).
Only an https:// address is passed on; anything else becomes null.

    --hive-json   the card payload as JSON; exit 0 also for a broken file, so
                  the hive shows the reason instead of a stale card
    --demo        built-in defaults only, the local file is not read
    (neither)     a plain listing; exit 2 for a broken file
"""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import unicodedata

VERSION = 1
CONFIG_ENV = "MUSEHIVE_MODEL_POOL"
ROLES = ("worker", "guard", "scout")
FLOORS = {"r5h": 5.0, "r7d": 5.0}
SOURCES = ("config", "builtin", "demo")
FIELDS = ("id", "label", "vendor", "client", "family", "model", "roles", "enabled", "url")
# Host without credentials, then printable ASCII only: no spaces, controls or quotes.
URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?(?:[/?#](?:(?![<>\"'`\\])[!-~])*)?")
MAX_BYTES = 256 * 1024
MAX_POOLS, MAX_ROLES, MAX_URL = 24, 8, 300


def _load_shared_model_pool():
    """Prefer Work Cloud's stdlib-only `live.model_pool` when available; fall back cleanly."""
    try:
        from live import model_pool as shared  # type: ignore[import-not-found]
        if hasattr(shared, "parse_model_pool_data") and hasattr(shared, "resolve_pool_path"):
            return shared
    except Exception:
        pass
    here = Path(__file__).resolve()
    candidates = [
        parent / "work-cloud" / "live" / "model_pool.py"
        for parent in here.parents
        if (parent / "work-cloud" / "live" / "model_pool.py").is_file()
    ]
    for cand in candidates:
        try:
            spec = importlib.util.spec_from_file_location("_workcloud_live_model_pool", cand)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if hasattr(mod, "parse_model_pool_data") and hasattr(mod, "resolve_pool_path"):
                    return mod
        except Exception:
            continue
    return None


_SHARED_POOL = _load_shared_model_pool()

# Built-in public defaults in priority order: official pages only, nothing personal.
DEFAULT_POOLS = (
    {"id": "claude", "label": "Claude", "vendor": "claude", "client": "claude",
     "family": "claude", "model": "fable", "roles": ["worker", "guard", "scout"],
     "enabled": True, "url": "https://claude.ai/settings/usage"},
    {"id": "codex", "label": "Codex", "vendor": "codex", "client": "codex",
     "family": "openai", "model": "gpt-6.2-astra", "roles": ["worker", "guard", "scout"],
     "enabled": True, "url": "https://chatgpt.com/codex/settings/usage"},
    {"id": "agy_gemini", "label": "AGY · Gemini", "vendor": "antigravity", "client": "agy",
     "family": "gemini", "model": "gemini-4-neon-high", "roles": ["guard", "scout"],
     "enabled": True, "url": "https://one.google.com"},
    {"id": "agy_claude", "label": "AGY · Claude/GPT", "vendor": "antigravity",
     "client": "agy", "family": "claude", "model": "claude-opus-5-5-high",
     "roles": ["worker", "guard", "scout"], "enabled": True,
     "url": "https://one.google.com"},
    {"id": "devin", "label": "Devin", "vendor": "devin", "client": "devin",
     "family": "devin", "model": "default", "roles": ["worker", "guard", "scout"],
     "enabled": False, "url": "https://app.devin.ai/settings"},
)
_DEFAULT_BY_ID = {p["id"]: p for p in DEFAULT_POOLS}


class PoolError(Exception):
    """The config cannot be used. The message is one short line built from fixed
    words, a position and a field name: it is shown on the page as it is."""


# ---------- pure functions -----------------------------------------------------

def clean_text(text, limit):
    """One line without control characters, capped at `limit`."""
    flat = "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text))
    return " ".join(flat.split())[:limit].strip()


def clean_url(text):
    """An https:// address safe to put in an href, else None (http, javascript:,
    data:, file://, credentials before the host, spaces, control characters and
    quotes all fail)."""
    if not isinstance(text, str) or len(text) > MAX_URL:
        return None
    return text if URL_RE.fullmatch(text) else None


def ident(value, where):
    """A matching key by the router's rule: a non-empty string, stripped and lowercased."""
    if not isinstance(value, str) or not value.strip():
        raise PoolError(f"{where} 须为非空字符串")
    return value.strip().lower()


def builtin_pools():
    return [dict(p, roles=list(p["roles"])) for p in DEFAULT_POOLS]


def clean_pool(raw, where):
    """(router id, the pool as the card shows it). What is accepted is the router's
    rule; the nine display fields are then cut to one short clean line each."""
    if not isinstance(raw, dict):
        raise PoolError(f"{where} 须为对象")
    pid = ident(raw.get("id"), f"{where}.id")
    base = _DEFAULT_BY_ID.get(pid, {})

    def key(name, fallback):
        return ident(raw[name], f"{where}.{name}") if name in raw else base.get(name, fallback)

    def text(value, limit=40):
        return clean_text(value, limit) or "?"

    client = key("client", pid)
    family = key("family", client)
    roles = raw.get("roles", base.get("roles", list(ROLES)))
    if not isinstance(roles, list):
        raise PoolError(f"{where}.roles 须为列表")
    roles = [ident(r, f"{where}.roles[{n}]") for n, r in enumerate(roles)]
    enabled = raw.get("enabled", base.get("enabled", True))
    if not isinstance(enabled, bool):
        raise PoolError(f"{where}.enabled 须为布尔值")
    return pid, {
        "id": text(pid), "label": text(raw.get("label") or base.get("label") or pid),
        "vendor": text(raw.get("vendor") or base.get("vendor") or client).lower(),
        "client": text(client), "family": text(family),
        "model": text(raw.get("model") or base.get("model") or "default", 60),
        "roles": [r for r in (clean_text(r, 16) for r in roles) if r][:MAX_ROLES],
        "enabled": enabled, "url": clean_url(raw.get("url") or base.get("url"))}


def clean_floors(raw):
    """The two cooldown floors in percent; a missing one keeps its default."""
    if not isinstance(raw, dict):
        raise PoolError("floors 须为对象")
    floors = dict(FLOORS)
    for name in floors:
        if name in raw:
            val = raw[name]
            # The range test is False for NaN and for both infinities, so it proves finiteness.
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not 0 <= val <= 100:
                raise PoolError(f"floors.{name} 须为 0–100 的有限数")
            floors[name] = float(val)
    return floors


def _translate_shared_error(err):
    """Map a structured `live.model_pool` error to a zero-leak short Chinese message."""
    code = err.get("code")
    field = str(err.get("field") or "配置")
    if code in ("invalid_root", "invalid_version"):
        return f"配置须为 version 为 {VERSION} 的 JSON 对象"
    if code == "invalid_floors":
        return "floors 须为对象"
    if code == "invalid_floor_value":
        return f"{field} 须为 0–100 的有限数"
    if code in ("invalid_pools", "missing_pools"):
        return "pools 须为列表"
    if code == "too_many_pools":
        return f"pools 超过 {MAX_POOLS} 项"
    if code == "duplicate_pool_id":
        idx = err.get("index", 0)
        first = err.get("first_index", 0)
        return f"pools[{idx}].id 与 pools[{first}].id 重复"
    if code == "invalid_pool_entry":
        if "." not in field:
            return f"{field} 须为对象"
        if field.endswith(".roles") or field.endswith(".allowed_roles"):
            return f"{field} 须为列表"
        if field.endswith(".enabled") or field.endswith(".disabled"):
            return f"{field} 须为布尔值"
        return f"{field} 须为非空字符串"
    if code == "ambiguous_pool_entry":
        return f"{field} 配置存在歧义"
    return "配置有误"


def _card_pool_from_shared(p):
    def text(value, limit=40):
        return clean_text(value, limit) or "?"

    return {
        "id": text(p["id"]),
        "label": text(p.get("label") or p["id"]),
        "vendor": text(p.get("vendor") or p["client"]).lower(),
        "client": text(p["client"]),
        "family": text(p["family"]),
        "model": text(p.get("model") or "default", 60),
        "roles": [r for r in (clean_text(r, 16) for r in p.get("roles") or ()) if r][:MAX_ROLES],
        "enabled": bool(p["enabled"]),
        "url": clean_url(p.get("url")),
    }


def parse_config(text):
    """File text → (floors, pools); PoolError when the shape is not version 1."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise PoolError("配置 JSON 语法错误") from None
    if _SHARED_POOL is not None:
        parsed = _SHARED_POOL.parse_model_pool_data(
            data,
            source_path="<config>",
            strict=False,
            default_pools=DEFAULT_POOLS,
            max_pools=MAX_POOLS,
        )
        if not parsed.get("valid"):
            errs = parsed.get("authority_errors") or ()
            raise PoolError(_translate_shared_error(errs[0] if errs else {}))
        order = parsed.get("pool_order") or list((parsed.get("pools") or {}).keys())
        pools_map = parsed.get("pools") or {}
        return dict(parsed["floors"]), [_card_pool_from_shared(pools_map[pid]) for pid in order]
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise PoolError(f"配置须为 version 为 {VERSION} 的 JSON 对象")
    floors = clean_floors(data.get("floors", {}))
    if "pools" not in data:
        return floors, builtin_pools()
    if not isinstance(data["pools"], list):
        raise PoolError("pools 须为列表")
    if len(data["pools"]) > MAX_POOLS:
        raise PoolError(f"pools 超过 {MAX_POOLS} 项")
    pools, seen = [], {}
    for n, raw in enumerate(data["pools"]):
        pid, pool = clean_pool(raw, f"pools[{n}]")
        if pid in seen:
            raise PoolError(f"pools[{n}].id 与 pools[{seen[pid]}].id 重复")
        seen[pid] = n
        pools.append(pool)
    return floors, pools


# ---------- configuration ------------------------------------------------------

def config_path(flag=None, env=None):
    """(path, named): named is True when the flag or the variable chose the path."""
    if _SHARED_POOL is not None:
        return _SHARED_POOL.resolve_pool_path(flag, env=env)
    env = os.environ if env is None else env
    explicit = flag if flag is not None else env.get(CONFIG_ENV) or None
    if explicit is not None:
        return Path(explicit).expanduser(), True
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "swarm-hive" / "model-pool.json", False


def read_config(path, named):
    """The file's text, or None when the built-in defaults apply: the path was not
    named and nothing is there. lstat decides that, so a dangling link, a folder
    and a path that may not be looked at (PermissionError) are errors, not absence."""
    try:
        if not named:
            try:
                os.lstat(path)
            except FileNotFoundError:
                return None
        with open(path, "rb") as handle:
            blob = handle.read(MAX_BYTES + 1)
    except OSError as e:
        if named and isinstance(e, FileNotFoundError):
            raise PoolError("显式配置文件不存在") from None
        raise PoolError(f"配置文件读不了（{type(e).__name__}）") from None
    if len(blob) > MAX_BYTES:
        raise PoolError(f"配置文件超过 {MAX_BYTES // 1024} KB")
    try:
        return blob.decode("utf-8")
    except UnicodeDecodeError:
        raise PoolError("配置文件不是 UTF-8 文本") from None


def hive_payload(flag=None, env=None, demo=False):
    """The card payload. Never raises for anything the file holds."""
    out = {"status": "ok", "configured": False, "source": "demo" if demo else "builtin",
           "floors": dict(FLOORS), "active": [], "unused": []}
    pools = builtin_pools()
    if not demo:
        try:
            text = read_config(*config_path(flag, env))
            if text is not None:
                out.update(configured=True, source="config")
                out["floors"], pools = parse_config(text)
        except PoolError as e:
            return {**out, "status": "error", "configured": True, "source": "config",
                    "reason": str(e)}
    out["active"] = [p for p in pools if p["enabled"]]
    out["unused"] = [p for p in pools if not p["enabled"]]
    return out


# ---------- command line -------------------------------------------------------

def listing(payload):
    floors = payload["floors"]
    yield (f"model pool · {payload['source']} · cooldown at or under "
           f"5h {floors['r5h']:g}% / 7d {floors['r7d']:g}%")
    for key in ("active", "unused"):
        yield f"{key} ({len(payload[key])})"
        for p in payload[key]:
            yield (f"  {p['id']:<12} {p['model']:<24} {','.join(p['roles']):<20} "
                   f"{p['url'] or '-'}")


def main(argv=None, env=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(
        description="Read-only view of the swarm's model pools.")
    parser.add_argument("--config", help="path of model-pool.json")
    parser.add_argument("--hive-json", action="store_true",
                        help="print the card payload as JSON")
    parser.add_argument("--demo", action="store_true",
                        help="built-in defaults only; the local file is not read")
    args = parser.parse_args(argv)
    payload = hive_payload(args.config, env, args.demo)
    if args.hive_json:
        print(json.dumps(payload, allow_nan=False), file=out)
        return 0
    if payload["status"] != "ok":
        print(f"model_pool: {payload['reason']}", file=err)
        return 2
    print("\n".join(listing(payload)), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
