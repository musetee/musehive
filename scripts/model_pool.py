"""Model pool viewer: which model pools the swarm uses and which it leaves unused.

Strictly read-only; shares parsing rules with Work Cloud (`live.model_pool`) with a
minimal standalone fallback when `work-cloud` is absent. Never leaks paths or config
values in error strings.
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
URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(?::\d{1,5})?(?:[/?#](?:(?![<>\"'`\\])[!-~])*)?")
MAX_BYTES, MAX_POOLS, MAX_ROLES, MAX_URL = 256 * 1024, 24, 8, 300


def _load_shared_pool():
    try:
        from live import model_pool as mod  # type: ignore[import-not-found]
        return mod if hasattr(mod, "parse_model_pool_data") else None
    except Exception:
        pass
    for parent in Path(__file__).resolve().parents:
        cand = parent / "work-cloud" / "live" / "model_pool.py"
        if cand.is_file():
            try:
                spec = importlib.util.spec_from_file_location("_wc_model_pool", cand)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    return mod
            except Exception:
                continue
    return None


_SHARED_POOL = _load_shared_pool()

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
    """Zero-leak short Chinese validation reason safe to display on the Hive card."""


def clean_text(text, limit):
    flat = "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text))
    return " ".join(flat.split())[:limit].strip()


def clean_url(text):
    return text if (isinstance(text, str) and len(text) <= MAX_URL and URL_RE.fullmatch(text)) else None


def ident(value, where):
    if not isinstance(value, str) or not value.strip():
        raise PoolError(f"{where} 须为非空字符串")
    return value.strip().lower()


def builtin_pools():
    return [dict(p, roles=list(p["roles"])) for p in DEFAULT_POOLS]


def _card_pool(raw_id, p, base=None):
    base = base or {}
    t = lambda v, lim=40: clean_text(v, lim) or "?"
    roles = [r for r in (clean_text(r, 16) for r in (p.get("roles") or ())) if r][:MAX_ROLES]
    return {
        "id": t(raw_id),
        "label": t(p.get("label") or base.get("label") or raw_id),
        "vendor": t(p.get("vendor") or base.get("vendor") or p["client"]).lower(),
        "client": t(p["client"]),
        "family": t(p["family"]),
        "model": t(p.get("model") or base.get("model") or "default", 60),
        "roles": roles,
        "enabled": bool(p["enabled"]),
        "url": clean_url(p.get("url") or base.get("url")),
    }


def parse_config(text):
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise PoolError("配置 JSON 语法错误") from None
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise PoolError(f"配置须为 version 为 {VERSION} 的 JSON 对象")
    if "floors" in data and not isinstance(data["floors"], dict):
        raise PoolError("floors 须为对象")
    for k in FLOORS:
        if "floors" in data and k in data["floors"]:
            v = data["floors"][k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
                raise PoolError(f"floors.{k} 须为 0–100 的有限数")
    if "pools" in data:
        if not isinstance(data["pools"], list):
            raise PoolError("pools 须为列表")
        if len(data["pools"]) > MAX_POOLS:
            raise PoolError(f"pools 超过 {MAX_POOLS} 项")
        seen = {}
        for n, raw in enumerate(data["pools"]):
            if not isinstance(raw, dict):
                raise PoolError(f"pools[{n}] 须为对象")
            pid = ident(raw.get("id"), f"pools[{n}].id")
            if pid in seen:
                raise PoolError(f"pools[{n}].id 与 pools[{seen[pid]}].id 重复")
            seen[pid] = n
            for k in ("client", "family"):
                if k in raw:
                    ident(raw[k], f"pools[{n}].{k}")
            if "roles" in raw:
                if not isinstance(raw["roles"], list):
                    raise PoolError(f"pools[{n}].roles 须为列表")
                for i, r in enumerate(raw["roles"]):
                    ident(r, f"pools[{n}].roles[{i}]")
            if "enabled" in raw and not isinstance(raw["enabled"], bool):
                raise PoolError(f"pools[{n}].enabled 须为布尔值")
    else:
        floors = {k: float((data.get("floors") or {}).get(k, FLOORS[k])) for k in FLOORS}
        return floors, builtin_pools()

    if _SHARED_POOL is not None:
        parsed = _SHARED_POOL.parse_model_pool_data(data, source_path="<config>", strict=False)
        if not parsed.get("valid"):
            raise PoolError("配置有误")
        pmap = parsed["pools"]
        return dict(parsed["floors"]), [
            _card_pool(pid, pmap[pid], _DEFAULT_BY_ID.get(pid)) for pid in parsed["pool_order"]
        ]
    # Compact mixed-version fallback
    floors = {k: float((data.get("floors") or {}).get(k, FLOORS[k])) for k in FLOORS}
    pools = []
    for raw in data["pools"]:
        pid = raw["id"].strip().lower()
        base = _DEFAULT_BY_ID.get(pid, {})
        client = raw["client"].strip().lower() if "client" in raw else base.get("client", pid)
        family = raw["family"].strip().lower() if "family" in raw else base.get("family", client)
        pools.append(_card_pool(pid, {
            **base, **raw, "client": client, "family": family,
            "roles": [r.strip().lower() for r in raw.get("roles", base.get("roles", list(ROLES)))],
            "enabled": raw.get("enabled", base.get("enabled", True)),
        }, base))
    return floors, pools


def config_path(flag=None, env=None):
    if _SHARED_POOL is not None:
        return _SHARED_POOL.resolve_pool_path(flag, env=env)
    env = os.environ if env is None else env
    explicit = flag if flag is not None else env.get(CONFIG_ENV) or None
    if explicit is not None:
        return Path(explicit).expanduser(), True
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).expanduser() / "swarm-hive" / "model-pool.json", False


def read_config(path, named):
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
            return {**out, "status": "error", "configured": True, "source": "config", "reason": str(e)}
    out["active"] = [p for p in pools if p["enabled"]]
    out["unused"] = [p for p in pools if not p["enabled"]]
    return out


def listing(payload):
    floors = payload["floors"]
    yield f"model pool · {payload['source']} · cooldown at or under 5h {floors['r5h']:g}% / 7d {floors['r7d']:g}%"
    for key in ("active", "unused"):
        yield f"{key} ({len(payload[key])})"
        for p in payload[key]:
            yield f"  {p['id']:<12} {p['model']:<24} {','.join(p['roles']):<20} {p['url'] or '-'}"


def main(argv=None, env=None, out=None, err=None):
    out, err = out or sys.stdout, err or sys.stderr
    parser = argparse.ArgumentParser(description="Read-only view of the swarm's model pools.")
    parser.add_argument("--config", help="path of model-pool.json")
    parser.add_argument("--hive-json", action="store_true", help="print the card payload as JSON")
    parser.add_argument("--demo", action="store_true", help="built-in defaults only; the local file is not read")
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
