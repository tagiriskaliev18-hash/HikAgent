"""Dated snapshot capture runner, archive index & Windows problem alerting."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
from pathlib import Path
from typing import Any

from .analyzer import analyze_image
from .config import is_nvr_configured, resolve_snapshots_dir
from .hikvision import HikvisionClient
from .notifier import send_windows_toast

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_NAME_RE = re.compile(r"[^\w\-]+", re.UNICODE)


def infer_slot(now: dt.datetime | None = None) -> str:
    cur = now or dt.datetime.now()
    return "morning" if cur.hour < 15 else "evening"


def _safe_slug(name: str) -> str:
    slug = _SAFE_NAME_RE.sub("_", name.strip()).strip("_")
    return slug[:36] or "cam"


def find_previous_snapshot(snapshots_dir: Path, channel: int, exclude_dir: Path | None = None) -> Path | None:
    prefix = f"ch{channel:02d}_"
    candidates: list[tuple[float, Path]] = []
    if not snapshots_dir.exists():
        return None
    for date_dir in snapshots_dir.iterdir():
        if not date_dir.is_dir() or not _DATE_RE.match(date_dir.name):
            continue
        for slot_dir in date_dir.iterdir():
            if not slot_dir.is_dir():
                continue
            if exclude_dir is not None and slot_dir.resolve() == exclude_dir.resolve():
                continue
            for fp in slot_dir.glob(f"{prefix}*.jpg"):
                candidates.append((fp.stat().st_mtime, fp))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def prune_old_snapshots(snapshots_dir: Path, keep_days: int) -> list[str]:
    if keep_days <= 0 or not snapshots_dir.exists():
        return []
    cutoff = dt.date.today() - dt.timedelta(days=keep_days)
    removed: list[str] = []
    for child in snapshots_dir.iterdir():
        if not child.is_dir() or not _DATE_RE.match(child.name):
            continue
        try:
            folder_date = dt.date.fromisoformat(child.name)
        except ValueError:
            continue
        if folder_date < cutoff:
            shutil.rmtree(child, ignore_errors=True)
            removed.append(child.name)
    return removed


def _render_report_md(report: dict[str, Any]) -> str:
    nvr = report.get("nvr_info", {})
    summ = report.get("summary", {})
    lines = [
        f"# Hikvision Snapshot Report — {report['date']} ({report['slot']})",
        "",
        f"- Время прогона: `{report['timestamp']}`",
        f"- Регистратор: `{nvr.get('device_name') or nvr.get('model') or report.get('host', '-')}` ({report.get('host', '-')})",
        f"- Итог камер: **OK {summ.get('ok', 0)}** / **Предупреждения {summ.get('warning', 0)}** / **Оффлайн {summ.get('offline', 0)}** (всего {summ.get('total', 0)})",
    ]
    disks = report.get("hdd", [])
    if disks:
        disk_str = ", ".join(f"{d['name']}: {d['status']}" for d in disks)
        lines.append(f"- Диски NVR: {disk_str}")
    lines.extend(["", "## Камеры", ""])
    for cam in report.get("cameras", []):
        issues = "; ".join(cam.get("issues", [])) or "-"
        lines.append(
            f"- **CH {cam['channel']:02d} · {cam['name']}** — `{cam['status'].upper()}` | метод `{cam.get('method', '-')}` | {issues}"
        )
    return "\n".join(lines) + "\n"


def run_capture(
    cfg: dict[str, Any],
    slot: str | None = None,
    channels_filter: list[int] | None = None,
    notify: bool = True,
    client: HikvisionClient | None = None,
) -> dict[str, Any]:
    """Capture snapshots for all (or selected) NVR channels into dated folder and analyze health."""
    if not is_nvr_configured(cfg) and client is None:
        return {
            "ok": False,
            "error": "NVR не настроен. Выполните hik-agent setup или укажите IP/логин/пароль в Настройках дэшборда.",
        }

    now = dt.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    chosen_slot = slot or infer_slot(now)
    snapshots_dir = resolve_snapshots_dir(cfg)
    run_dir = snapshots_dir / date_str / chosen_slot
    run_dir.mkdir(parents=True, exist_ok=True)

    hv = client or HikvisionClient(cfg)
    dev_info = hv.get_device_info()
    hdd_res = hv.get_hdd_status()
    ch_res = hv.list_channels()

    if not ch_res.get("ok") and not ch_res.get("channels"):
        err_msg = ch_res.get("error") or dev_info.get("error") or "Регистратор недоступен"
        report = {
            "ok": False,
            "demo_mode": False,
            "date": date_str,
            "slot": chosen_slot,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "host": cfg.get("nvr", {}).get("host", ""),
            "error": err_msg,
            "nvr_info": dev_info,
            "hdd": hdd_res.get("disks", []),
            "cameras": [],
            "summary": {"total": 0, "ok": 0, "warning": 0, "offline": 0},
        }
        (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "report.md").write_text(_render_report_md(report), encoding="utf-8")
        (snapshots_dir / "latest_status.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        if notify and cfg.get("notifications", {}).get("windows_toast", True):
            send_windows_toast("Hikvision NVR недоступен", err_msg[:180])
        return report

    channels = ch_res.get("channels", [])
    if channels_filter:
        wanted = set(channels_filter)
        channels = [c for c in channels if c["channel"] in wanted]

    # Load existing report if filtering single channel so other cameras in this slot stay intact
    existing_by_ch: dict[int, dict[str, Any]] = {}
    report_path = run_dir / "report.json"
    if channels_filter and report_path.exists():
        try:
            old_rep = json.loads(report_path.read_text(encoding="utf-8"))
            for item in old_rep.get("cameras", []):
                existing_by_ch[int(item["channel"])] = item
        except Exception:
            pass

    thresholds = cfg.get("analysis", {})
    captured_items: list[dict[str, Any]] = []

    for ch in channels:
        ch_num = int(ch["channel"])
        ch_name = ch.get("name") or f"Камера {ch_num:02d}"
        fname = f"ch{ch_num:02d}_{_safe_slug(ch_name)}.jpg"
        out_jpg = run_dir / fname
        rel_url = f"/snapshots/{date_str}/{chosen_slot}/{fname}"
        cap_time = dt.datetime.now().strftime("%H:%M:%S")

        if not ch.get("online", True):
            captured_items.append(
                {
                    "channel": ch_num,
                    "stream_id": ch.get("stream_id", ch_num * 100 + 1),
                    "name": ch_name,
                    "ip": ch.get("ip", ""),
                    "online": False,
                    "status": "offline",
                    "issues": [f"Канал оффлайн ({ch.get('raw_status', 'no link')})"],
                    "method": "none",
                    "image_url": rel_url if out_jpg.exists() else "",
                    "image_path": str(out_jpg) if out_jpg.exists() else "",
                    "captured_at": cap_time,
                    "metrics": {"width": 0, "height": 0, "mean_luma": None, "std_luma": None, "frozen_diff": None},
                }
            )
            continue

        prev_jpg = find_previous_snapshot(snapshots_dir, ch_num, exclude_dir=run_dir)
        snap_res = hv.capture_snapshot(ch_num, ch.get("stream_id"), out_jpg)
        if not snap_res.get("ok"):
            captured_items.append(
                {
                    "channel": ch_num,
                    "stream_id": ch.get("stream_id", ch_num * 100 + 1),
                    "name": ch_name,
                    "ip": ch.get("ip", ""),
                    "online": False,
                    "status": "offline",
                    "issues": [f"Ошибка снимка: {snap_res.get('error', 'unknown')}"],
                    "method": snap_res.get("method", "isapi"),
                    "image_url": "",
                    "image_path": "",
                    "captured_at": cap_time,
                    "metrics": {"width": 0, "height": 0, "mean_luma": None, "std_luma": None, "frozen_diff": None},
                }
            )
            continue

        analysis = analyze_image(out_jpg, prev_image_path=prev_jpg, thresholds=thresholds)
        captured_items.append(
            {
                "channel": ch_num,
                "stream_id": ch.get("stream_id", ch_num * 100 + 1),
                "name": ch_name,
                "ip": ch.get("ip", ""),
                "online": True,
                "status": analysis["status"],
                "issues": analysis["issues"],
                "method": snap_res["method"],
                "image_url": rel_url,
                "image_path": str(out_jpg),
                "captured_at": cap_time,
                "metrics": {
                    "width": analysis["width"],
                    "height": analysis["height"],
                    "mean_luma": analysis["mean_luma"],
                    "std_luma": analysis["std_luma"],
                    "frozen_diff": analysis["frozen_diff"],
                },
            }
        )

    for item in captured_items:
        existing_by_ch[item["channel"]] = item
    all_cams = [existing_by_ch[k] for k in sorted(existing_by_ch)]

    ok_count = sum(1 for c in all_cams if c["status"] == "ok")
    warn_count = sum(1 for c in all_cams if c["status"] == "warning")
    off_count = sum(1 for c in all_cams if c["status"] in ("offline", "error"))

    disks = hdd_res.get("disks", [])
    bad_disks = [d for d in disks if not d.get("healthy", True)]

    report = {
        "ok": True,
        "demo_mode": False,
        "date": date_str,
        "slot": chosen_slot,
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "host": cfg.get("nvr", {}).get("host", ""),
        "error": None,
        "nvr_info": dev_info,
        "hdd": disks,
        "cameras": all_cams,
        "summary": {
            "total": len(all_cams),
            "ok": ok_count,
            "warning": warn_count,
            "offline": off_count,
        },
    }

    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "report.md").write_text(_render_report_md(report), encoding="utf-8")
    (snapshots_dir / "latest_status.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    keep_days = int(cfg.get("storage", {}).get("keep_days") or 60)
    prune_old_snapshots(snapshots_dir, keep_days)

    if notify and cfg.get("notifications", {}).get("windows_toast", True):
        problems = [c for c in all_cams if c["status"] != "ok"]
        if problems or bad_disks:
            bad_names = ", ".join(f"CH{c['channel']:02d}" for c in problems[:5])
            if len(problems) > 5:
                bad_names += f" (+{len(problems) - 5})"
            parts = []
            if problems:
                parts.append(f"Проблемы ({len(problems)}/{len(all_cams)}): {bad_names}")
            if bad_disks:
                parts.append("Ошибка HDD: " + ", ".join(d["name"] for d in bad_disks))
            send_windows_toast("Hikvision: обнаружены проблемы", " | ".join(parts))
        elif cfg.get("notifications", {}).get("notify_on_ok", False):
            send_windows_toast("Hikvision: снимок выполнен", f"Все {ok_count} камер в норме ({date_str} {chosen_slot})")

    return report


def list_archive_dates(snapshots_dir: Path) -> list[dict[str, Any]]:
    if not snapshots_dir.exists():
        return []
    entries: list[dict[str, Any]] = []
    for d in sorted(snapshots_dir.iterdir(), key=lambda p: p.name, reverse=True):
        if not d.is_dir() or not _DATE_RE.match(d.name):
            continue
        slots: dict[str, Any] = {}
        for slot_name in ("morning", "evening", "manual"):
            sp = d / slot_name
            rep_file = sp / "report.json"
            if sp.is_dir() and rep_file.exists():
                try:
                    rep = json.loads(rep_file.read_text(encoding="utf-8"))
                    summ = rep.get("summary", {})
                    slots[slot_name] = {
                        "total": summ.get("total", 0),
                        "ok": summ.get("ok", 0),
                        "problems": int(summ.get("warning", 0)) + int(summ.get("offline", 0)),
                        "timestamp": rep.get("timestamp", ""),
                    }
                except Exception:
                    slots[slot_name] = {"total": 0, "ok": 0, "problems": 0, "timestamp": ""}
        if slots:
            entries.append({"date": d.name, "slots": slots})
    return entries


def save_live_frame_photo(cfg: dict[str, Any], channel: int, frame_bytes: bytes) -> dict[str, Any]:
    """Save a live-viewed JPEG frame into snapshots/YYYY-MM-DD/live/chXX_HHMMSS.jpg without touching morning/evening."""
    now = dt.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    ts_compact = now.strftime("%H%M%S")
    snap_dir = resolve_snapshots_dir(cfg)
    live_dir = snap_dir / date_str / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    fname = f"ch{int(channel):02d}_{ts_compact}.jpg"
    out_path = live_dir / fname
    out_path.write_bytes(frame_bytes)
    return {
        "ok": True,
        "date": date_str,
        "slot": "live",
        "path": str(out_path),
        "url": f"/snapshots/{date_str}/live/{fname}",
        "bytes": len(frame_bytes),
    }


def load_run(snapshots_dir: Path, date_str: str, slot: str) -> dict[str, Any] | None:
    if not _DATE_RE.match(date_str) or slot not in ("morning", "evening", "manual"):
        return None
    rep_file = snapshots_dir / date_str / slot / "report.json"
    if not rep_file.exists():
        return None
    try:
        return json.loads(rep_file.read_text(encoding="utf-8"))
    except Exception:
        return None
