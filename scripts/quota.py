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
# codexbar may stamp updatedAt from a server clock a little ahead of ours.
CLOCK_SKEW = timedelta(seconds=120)
# Each codexbar call must finish well inside the hive panel limit (40 s); calls run in parallel.
CALL_TIMEOUT = 30
INSTALL_HINT = "https://github.com/steipete/CodexBar/releases"

NO_DATA = "无数据"   # no usable number, unknown reset time or unknown sample time
STALE = "待刷新"     # the sample is older than 15 minutes or the reset point has passed


def _load_shared_quota_module():
    """Import `live.quota` when available (mixed-version safe; returns None if absent)."""
    try:
        from live import quota as shared_quota
        if hasattr(shared_quota, "normalize_codexbar_windows"):
            return shared_quota
    except Exception:
        pass
    candidates = []
    env_root = os.environ.get("WORK_CLOUD_ROOT")
    if env_root:
        candidates.append(Path(env_root).expanduser())
    # Standard sibling checkout layout: ~/projects/tools/{musehive/musehive/scripts/quota.py, work-cloud}
    candidates.append(Path(__file__).resolve().parents[3] / "work-cloud")
    for root in candidates:
        if (root / "live" / "quota.py").is_file():
            root_str = str(root)
            if root_str not in sys.path:
                sys.path.insert(0, root_str)
            try:
                from live import quota as shared_quota
                if hasattr(shared_quota, "normalize_codexbar_windows"):
                    return shared_quota
            except Exception:
                continue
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


def _structured_from_record(record, now):
    """Build canonical structured window records before any human display formatting."""
    shared = _load_shared_quota_module()
    now_ts = now.timestamp()
    if shared is not None:
        try:
            return shared.normalize_codexbar_windows(
                record,
                provider_hint=str(record.get("provider") or "unknown").strip().lower(),
                now_ts=now_ts,
                tz_name="UTC",
                stale_after_s=FRESH.total_seconds(),
                source="codexbar_json",
                provenance="codexbar_json",
            )
        except Exception:
            pass

    # Mixed-version local fallback preserving the same canonical structured fields
    provider = str(record.get("provider") or "unknown").strip().lower()
    observed = timestamp((record.get("usage") or {}).get("updatedAt"))
    obs_ts = round(observed.timestamp(), 6) if observed else None
    obs_iso = observed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if observed else None
    out = []
    merged = {}
    for title, window in windows(record):
        reset = timestamp(window.get("resetsAt"))
        if reset and reset.year <= 1970:
            reset = None
        used = window.get("usedPercent")
        numeric = type(used) in (float, int) and 0 <= used <= 100
        used_pct = round(float(used), 2) if numeric else None
        rem_pct = round(100.0 - used_pct, 2) if used_pct is not None else None
        minutes = window.get("windowMinutes")
        dur_s = minutes * 60 if type(minutes) is int and minutes > 0 else None
        reset_ts = round(reset.timestamp(), 6) if reset else None
        reset_iso = reset.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if reset else None
        key = (minutes, used_pct, reset_ts) if type(minutes) is int and minutes > 0 else None
        if key is not None and key in merged:
            existing = merged[key]
            lbls = existing["_labels"]
            if title not in lbls:
                lbls.append(title)
                existing["window_label"] = " / ".join(lbls)
            continue
        raw_age = (now_ts - obs_ts) if obs_ts is not None else None
        freshness_s = round(max(0.0, raw_age), 3) if raw_age is not None else None
        stale = bool(
            rem_pct is None
            or obs_ts is None
            or (raw_age is not None and (raw_age > FRESH.total_seconds() or raw_age < -CLOCK_SKEW.total_seconds()))
            or (reset_ts is not None and reset_ts <= now_ts)
        )
        status = "unknown" if rem_pct is None else ("stale" if stale else "ok")
        wkey = duration_text(minutes) or title.strip().lower().replace(" ", "_") or "unknown"
        item = {
            "provider": provider,
            "account_id": "shared",
            "account_scope": "shared",
            "limit_id": provider,
            "model_group": title,
            "window_key": wkey,
            "window_label": title,
            "window_duration_s": dur_s,
            "unit": "percent" if rem_pct is not None else "unknown",
            "remaining": rem_pct,
            "used": used_pct,
            "used_percent": used_pct,
            "remaining_percent": rem_pct,
            "observed_at": obs_iso,
            "observed_at_ts": obs_ts,
            "resets_at": reset_iso,
            "resets_at_ts": reset_ts,
            "reset_source": "detected" if reset_ts is not None else "unknown",
            "freshness_s": freshness_s,
            "stale": stale,
            "status": status,
            "source": "codexbar_json",
            "provenance": "codexbar_json",
            "_labels": [title],
        }
        out.append(item)
        if key is not None:
            merged[key] = item
    for item in out:
        item.pop("_labels", None)
    return out


def describe(record, now=None):
    now = now or datetime.now(timezone.utc)
    structured_list = _structured_from_record(record, now)
    rows = []
    for sw in structured_list:
        obs_dt = timestamp(sw.get("observed_at"))
        res_dt = timestamp(sw.get("resets_at"))
        used = sw.get("used_percent")
        dur_s = sw.get("window_duration_s")
        minutes = dur_s // 60 if isinstance(dur_s, int) and dur_s > 0 and dur_s % 60 == 0 else None
        state = window_state(used, res_dt, obs_dt, now)
        row = dict(
            window=sw.get("window_label") or sw.get("window_key") or "window",
            duration=duration_text(minutes),
            remaining_percent=None if state else round(100 - used, 2),
            state=state or "ok",
            resets_at=display_time(res_dt),
            observed_at=display_time(obs_dt),
            # Structured provider metadata preserved before human formatting:
            window_key=sw.get("window_key"),
            window_duration_s=dur_s,
            unit=sw.get("unit", "unknown"),
            remaining=sw.get("remaining"),
            used_percent=used,
            resets_at_iso=sw.get("resets_at"),
            resets_at_ts=sw.get("resets_at_ts"),
            observed_at_iso=sw.get("observed_at"),
            observed_at_ts=sw.get("observed_at_ts"),
            freshness_s=sw.get("freshness_s"),
            stale=bool(sw.get("stale", state is not None)),
            status=sw.get("status", "unknown"),
            source=sw.get("source", "codexbar_json"),
            provenance=sw.get("provenance", "codexbar_json"),
            account_id=sw.get("account_id", "shared"),
            account_scope=sw.get("account_scope", "shared"),
            limit_id=sw.get("limit_id", sw.get("provider")),
            model_group=sw.get("model_group"),
            structured=sw,
        )
        rows.append(row)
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
                    return dict(
                        provider=provider,
                        windows=rows,
                        structured_windows=[r["structured"] for r in rows if isinstance(r.get("structured"), dict)],
                    )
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
    all_structured_windows = []
    for result in results:
        rows = []
        structured_windows = []
        for r in result.get("windows", []):
            pct = r["remaining_percent"]
            rows.append([window_text(r), r["state"] if pct is None else f"{pct:g}%",
                         r["resets_at"], r["observed_at"]])
            if isinstance(r.get("structured"), dict):
                structured_windows.append(r["structured"])
        if not structured_windows and isinstance(result.get("structured_windows"), list):
            structured_windows = list(result["structured_windows"])
        section = {"heading": result["provider"], "columns": COLUMNS, "rows": rows}
        if structured_windows:
            section["structured_windows"] = structured_windows
            all_structured_windows.extend(structured_windows)
        if "reason" in result:
            section["note"] = "未知 · " + result["reason"]
            failed.append(f"{result['provider']}：{result['reason']}")
        sections.append(section)
    payload = {"status": "ok", "sections": sections, "structured_windows": all_structured_windows}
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
