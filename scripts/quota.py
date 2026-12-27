"""Query the four swarm providers and print only quota fields, in local time.

--json      structured result per provider (for agents)
--hive-json one swarm-hive panel (swarm-hive/references/panel-contract.md)
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROVIDERS = ("claude", "codex", "devin", "antigravity")
PANEL_ID = "swarm-quota"
PANEL_TITLE = "额度"
COLUMNS = ["窗口", "剩余", "重置", "采集"]
FRESH = timedelta(minutes=15)
CLOCK_SKEW = timedelta(seconds=120)
CALL_TIMEOUT = 30
INSTALL_HINT = "https://github.com/steipete/CodexBar/releases"
NO_DATA, STALE = "无数据", "待刷新"


def _load_shared_quota():
    """Import shared `live.quota` normalizer when available (mixed-version safe)."""
    for root in (os.environ.get("WORK_CLOUD_ROOT"), Path(__file__).resolve().parents[3] / "work-cloud"):
        if root and (Path(root).expanduser() / "live" / "quota.py").is_file():
            rstr = str(Path(root).expanduser())
            if rstr not in sys.path:
                sys.path.insert(0, rstr)
            break
    try:
        from live import quota as shared_quota
        return shared_quota if hasattr(shared_quota, "normalize_codexbar_windows") else None
    except Exception:
        return None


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


def duration_text(minutes):
    if type(minutes) is not int or minutes <= 0:
        return ""
    for size, unit in ((1440, "d"), (60, "h")):
        if minutes % size == 0:
            return f"{minutes // size}{unit}"
    return f"{minutes}m"


def window_state(used, reset, observed, now):
    numeric = type(used) in (float, int) and 0 <= used <= 100
    if not numeric or reset is None or observed is None or observed > now + CLOCK_SKEW:
        return NO_DATA
    if now - observed > FRESH or reset <= now:
        return STALE
    return None


def describe(record, now=None):
    now = now or datetime.now(timezone.utc)
    shared = _load_shared_quota()
    if shared is not None:
        rows = []
        for sw in shared.normalize_codexbar_windows(
            record,
            provider_hint=str(record.get("provider") or "unknown").lower(),
            now_ts=now.timestamp(),
            tz_name="UTC",
            stale_after_s=FRESH.total_seconds(),
            allow_external_provider=True,
        ):
            obs_dt, res_dt = timestamp(sw.get("observed_at")), timestamp(sw.get("resets_at"))
            used, dur_s = sw.get("used_percent"), sw.get("window_duration_s")
            mins = dur_s // 60 if isinstance(dur_s, int) and dur_s > 0 and dur_s % 60 == 0 else None
            state = window_state(used, res_dt, obs_dt, now)
            rows.append(dict(
                window=sw.get("window_label") or sw.get("window_key") or "window",
                duration=duration_text(mins),
                remaining_percent=None if state else round(100 - used, 2),
                state=state or "ok",
                resets_at=display_time(res_dt),
                observed_at=display_time(obs_dt),
                structured=sw,
            ))
        return rows

    usage = record.get("usage") or {}
    labels = record.get("rateWindowLabels") or {}
    observed = timestamp(usage.get("updatedAt"))
    pairs = [(labels.get(k, k), usage[k]) for k in ("primary", "secondary", "tertiary") if usage.get(k)]
    pairs += [(e["title"], e["window"]) for e in (usage.get("extraRateWindows") or [])]
    rows, seen = [], {}
    for title, win in pairs:
        reset = timestamp(win.get("resetsAt"))
        reset = None if reset and reset.year <= 1970 else reset
        used, mins = win.get("usedPercent"), win.get("windowMinutes")
        key = (mins, used, reset) if type(mins) is int and mins > 0 else None
        if key is not None and key in seen:
            if title not in seen[key]["window"].split(" / "):
                seen[key]["window"] += f" / {title}"
            continue
        state = window_state(used, reset, observed, now)
        row = dict(
            window=title, duration=duration_text(mins),
            remaining_percent=None if state else round(100 - used, 2),
            state=state or "ok", resets_at=display_time(reset), observed_at=display_time(observed),
        )
        rows.append(row)
        if key is not None:
            seen[key] = row
    return rows


def collect(provider):
    try:
        proc = subprocess.run(
            ["codexbar", "usage", "--provider", provider, "--format", "json"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=CALL_TIMEOUT,
        )
        records = json.loads(proc.stdout)
        matches = [r for r in records if r.get("provider") == provider]
        if len(matches) == 1:
            record = matches[0]
            if record.get("usage") and not proc.returncode:
                rows = describe(record)
                if rows:
                    sws = [r["structured"] for r in rows if isinstance(r.get("structured"), dict)]
                    return dict(provider=provider, windows=rows, **({"structured_windows": sws} if sws else {}))
            if "only supported on macOS" in str(record.get("error", "")):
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
    sections, failed, all_sw = [], [], []
    for result in results:
        rows = []
        sws = list(result.get("structured_windows") or [])
        for r in result.get("windows", []):
            pct = r["remaining_percent"]
            rows.append([window_text(r), r["state"] if pct is None else f"{pct:g}%",
                         r["resets_at"], r["observed_at"]])
            if not sws and isinstance(r.get("structured"), dict):
                sws.append(r["structured"])
        section = {"heading": result["provider"], "columns": COLUMNS, "rows": rows}
        if sws:
            section["structured_windows"] = sws
            all_sw.extend(sws)
        if "reason" in result:
            section["note"] = "未知 · " + result["reason"]
            failed.append(f"{result['provider']}：{result['reason']}")
        sections.append(section)
    payload = {"status": "ok", "sections": sections, "structured_windows": all_sw}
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
    except Exception as exc:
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
