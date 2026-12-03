"""Query the four swarm providers and print only quota fields, in local time.

--json      structured result per provider (for agents)
--hive-json one swarm-hive panel (swarm-hive/references/panel-contract.md)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import shutil
import subprocess

PROVIDERS = ("claude", "codex", "devin", "antigravity")
PANEL_ID = "swarm-quota"
PANEL_TITLE = "额度"
COLUMNS = ["窗口", "剩余", "重置", "采集"]
FRESH = timedelta(minutes=15)
# codexbar may stamp updatedAt from a server clock a little ahead of ours.
CLOCK_SKEW = timedelta(seconds=120)
# Each codexbar call must finish well inside the hive panel limit (40 s); calls run in parallel.
CALL_TIMEOUT = 30
INSTALL_HINT = "https://github.com/steipete/CodexBar/releases"

NO_DATA = "无数据"   # no usable number, unknown reset time or unknown sample time
STALE = "待刷新"     # the sample is older than 15 minutes or the reset point has passed


def timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo:
                return parsed
        except ValueError:
            pass
    return None


def display_time(value):
    return value.astimezone().strftime("%m-%d %H:%M %Z") if value else "未知"


def windows(record):
    usage = record.get("usage") or {}
    labels = record.get("rateWindowLabels") or {}
    for key in ("primary", "secondary", "tertiary"):
        if usage.get(key):
            yield labels.get(key, key), usage[key]
    for extra in usage.get("extraRateWindows") or []:
        yield extra["title"], extra["window"]


def duration_text(minutes):
    """7d / 5h / 90m; an unknown or non-integer length stays empty."""
    if type(minutes) is not int or minutes <= 0:
        return ""
    for size, unit in ((1440, "d"), (60, "h")):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


def window_state(used, reset, observed, now):
    """None when the window has a fresh reading, else NO_DATA or STALE."""
    numeric = type(used) in (float, int) and 0 <= used <= 100
    if not numeric or reset is None or observed is None or observed > now + CLOCK_SKEW:
        return NO_DATA
    if now - observed > FRESH or reset <= now:
        return STALE
    return None


def describe(record, now=None):
    now = now or datetime.now(timezone.utc)
    observed = timestamp(record["usage"].get("updatedAt"))
    rows = []
    merged = {}
    for title, window in windows(record):
        reset = timestamp(window.get("resetsAt"))
        if reset and reset.year <= 1970:
            reset = None
        used = window.get("usedPercent")
        minutes = window.get("windowMinutes")
        # The same window reported under two labels (agy: "Gemini Models" and "Gemini weekly"):
        # same length, same use, same reset -> one row. An unknown length never merges.
        key = (minutes, used, reset) if type(minutes) is int else None
        if key is not None and key in merged:
            row = merged[key]
            if title not in row["labels"]:
                row["labels"].append(title)
                row["window"] = " / ".join(row["labels"])
            continue
        state = window_state(used, reset, observed, now)
        row = dict(window=title, labels=[title],
                   duration=duration_text(minutes),
                   remaining_percent=None if state else round(100 - used, 2),
                   state=state or "ok",
                   resets_at=display_time(reset),
                   observed_at=display_time(observed))
        rows.append(row)
        if key is not None:
            merged[key] = row
    for row in rows:
        del row["labels"]
    return rows


def collect(provider):
    try:
        proc = subprocess.run(["codexbar", "usage", "--provider", provider, "--format", "json"],
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=CALL_TIMEOUT)
        records = json.loads(proc.stdout)
        matches = [r for r in records if r.get("provider") == provider]
        if len(matches) == 1:
            record = matches[0]
            if record.get("usage") and not proc.returncode:
                rows = describe(record)
                if rows:
                    return dict(provider=provider, windows=rows)
            message = str(record.get("error", ""))
            if "only supported on macOS" in message:
                return dict(provider=provider, reason="该版本的读取方式仅支持 macOS")
        reason = "未取得唯一账号的额度窗口"
    except FileNotFoundError:
        reason = "未找到 codexbar"
    except subprocess.TimeoutExpired:
        reason = "查询超时"
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        reason = "查询失败或返回格式无法识别"
    return dict(provider=provider, reason=reason)


def collect_all():
    with ThreadPoolExecutor(max_workers=len(PROVIDERS)) as pool:
        return list(pool.map(collect, PROVIDERS))


def window_text(row):
    return f"{row['window']} {row['duration']}".strip()


def hive_payload(results):
    sections = []
    failed = []
    for result in results:
        rows = []
        for r in result.get("windows", []):
            pct = r["remaining_percent"]
            rows.append([window_text(r), r["state"] if pct is None else f"{pct:g}%",
                         r["resets_at"], r["observed_at"]])
        section = {"heading": result["provider"], "columns": COLUMNS, "rows": rows}
        if "reason" in result:
            section["note"] = "未知 · " + result["reason"]
            failed.append(f"{result['provider']}：{result['reason']}")
        sections.append(section)
    payload = {"status": "ok", "sections": sections}
    if failed and len(failed) == len(results):
        payload.update(status="error", reason="四家都没有读数（" + "；".join(failed) + "）")
    elif failed:
        payload["status"] = "partial"
    return payload


def hive_main():
    try:
        if shutil.which("codexbar") is None:
            payload = {"status": "error", "sections": [],
                       "reason": f"未找到 codexbar：PATH 里没有这个命令（安装见 {INSTALL_HINT}）"}
        else:
            payload = hive_payload(collect_all())
    except Exception as exc:  # the panel must still print valid JSON with exit 0
        payload = {"status": "error", "sections": [],
                   "reason": f"插件内部错误：{type(exc).__name__}"}
    observed = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
    print(json.dumps({"hive": 1, "panel": PANEL_ID, "title": PANEL_TITLE,
                      "observed_at": observed, **payload}, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--hive-json", action="store_true")
    args = parser.parse_args()
    if args.hive_json:
        hive_main()
        return
    results = collect_all()
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
        return
    for result in results:
        print(result["provider"])
        if "reason" in result:
            print("  未知 ·", result["reason"])
        for row in result.get("windows", []):
            pct = row["remaining_percent"]
            remaining = row["state"] if pct is None else f"剩 {pct:g}%"
            print(f"  {window_text(row)} · {remaining} · "
                  f"重置 {row['resets_at']} · 采集 {row['observed_at']}")


if __name__ == "__main__":
    main()
