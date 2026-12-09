"""Multi-NVR dated snapshot archiver, live photo saver, and Windows problem alerting."""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import threading
import urllib.parse
from pathlib import Path
from typing import Any

from .analyzer import analyze_image
from .config import cfg_for_nvr, get_nvr_by_id, get_nvrs, is_nvr_configured, resolve_meta_dir, resolve_snapshots_dir
from .hikvision import HikvisionClient
from .notifier import send_windows_toast

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_NAME_RE = re.compile(r"[^\w\-]+", re.UNICODE)
_SAFE_HOST_RE = re.compile(r"[^a-zA-Z0-9._-]+")
VALID_SLOTS = ("morning", "evening")
SLOT_FOLDERS: dict[str, str] = {"morning": "Утро", "evening": "Вечер"}
_NON_NVR_DIRS = frozenset({"morning", "evening", "manual", "live", "Утро", "Вечер"})
_LIVE_REPORT_LOCK = threading.Lock()


def _nvr_snap_folder(nvr: dict[str, Any] | None, fallback_id: str) -> str:
    """Folder name inside snapshots_dir/YYYY-MM-DD/: strictly the NVR IP/host (e.g. 192.168.1.64)."""
    host = str((nvr or {}).get("host") or "").strip()
    if host:
        clean = _SAFE_HOST_RE.sub("_", host).strip("._")
        if clean:
            return clean
    return fallback_id


def infer_slot(now: dt.datetime | None = None) -> str:
    cur = now or dt.datetime.now()
    return "morning" if cur.hour < 15 else "evening"


def normalize_slot(slot: str | None, now: dt.datetime | None = None) -> str:
    """Normalize any slot input strictly to 'morning' or 'evening' (never 'manual' or 'live')."""
    raw = str(slot or "").strip().lower()
    if raw in ("morning", "утро"):
        return "morning"
    if raw in ("evening", "вечер"):
        return "evening"
    return infer_slot(now)


def slot_folder_name(slot: str) -> str:
    """Visible folder name inside YYYY-MM-DD/<NVR_IP>/: strictly 'Утро' or 'Вечер'."""
    return SLOT_FOLDERS.get(normalize_slot(slot), "Утро")


def _safe_slug(name: str) -> str:
    slug = _SAFE_NAME_RE.sub("_", name.strip()).strip("_")
    return slug[:36] or "cam"


def find_previous_snapshot(
    snapshots_dir: Path,
    channel: int,
    nvr_id: str | None = None,
    nvr_folder: str | None = None,
    exclude_dir: Path | None = None,
) -> Path | None:
    prefix = f"ch{channel:02d}_"
    candidates: list[tuple[float, Path]] = []
    if not snapshots_dir.exists():
        return None
    for date_dir in snapshots_dir.iterdir():
        if not date_dir.is_dir() or not _DATE_RE.match(date_dir.name):
            continue
        search_roots: list[Path] = []
        for sub in (nvr_folder, nvr_id):
            if sub and (date_dir / sub).is_dir() and (date_dir / sub) not in search_roots:
                search_roots.append(date_dir / sub)
        if not search_roots:
            search_roots = [date_dir]
        for root in search_roots:
            for slot_dir in root.iterdir():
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
        f"- Регистратор: `{report.get('nvr_name') or nvr.get('device_name') or report.get('host', '-')}` ({report.get('host', '-')})",
        f"- Итог камер: **OK {summ.get('ok', 0)}** / **Внимание {summ.get('warning', 0)}** / **Оффлайн {summ.get('offline', 0)}** (всего {summ.get('total', 0)})",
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


def _run_capture_single(
    cfg: dict[str, Any],
    nvr: dict[str, Any],
    date_str: str,
    chosen_slot: str,
    channels_filter: list[int] | None = None,
    client: HikvisionClient | None = None,
) -> dict[str, Any]:
    now = dt.datetime.now()
    chosen_slot = normalize_slot(chosen_slot, now)
    slot_folder = slot_folder_name(chosen_slot)
    nvr_id = nvr["id"]
    nvr_name = nvr["name"]
    nvr_folder = _nvr_snap_folder(nvr, nvr_id)
    snapshots_dir = resolve_snapshots_dir(cfg)
    meta_dir = resolve_meta_dir(cfg)
    run_dir = snapshots_dir / date_str / nvr_folder / slot_folder
    meta_run_dir = meta_dir / date_str / nvr_id / chosen_slot
    run_dir.mkdir(parents=True, exist_ok=True)
    meta_run_dir.mkdir(parents=True, exist_ok=True)

    hv = client or HikvisionClient(cfg_for_nvr(cfg, nvr))
    dev_info = hv.get_device_info()
    hdd_res = hv.get_hdd_status()
    ch_res = hv.list_channels()

    if not ch_res.get("ok") and not ch_res.get("channels"):
        err_msg = ch_res.get("error") or dev_info.get("error") or "Регистратор недоступен"
        report = {
            "ok": False,
            "demo_mode": False,
            "nvr_id": nvr_id,
            "nvr_name": nvr_name,
            "date": date_str,
            "slot": chosen_slot,
            "slot_folder": slot_folder,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "host": nvr.get("host", ""),
            "error": err_msg,
            "nvr_info": dev_info,
            "hdd": hdd_res.get("disks", []),
            "cameras": [],
            "summary": {"total": 0, "ok": 0, "warning": 0, "offline": 0},
        }
        (meta_run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        (meta_run_dir / "report.md").write_text(_render_report_md(report), encoding="utf-8")
        return report

    channels = ch_res.get("channels", [])
    if channels_filter:
        wanted = set(channels_filter)
        channels = [c for c in channels if c["channel"] in wanted]

    existing_by_ch: dict[int, dict[str, Any]] = {}
    report_path = meta_run_dir / "report.json"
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
        rel_url = (
            f"/snapshots/{date_str}/{urllib.parse.quote(nvr_folder)}"
            f"/{urllib.parse.quote(slot_folder)}/{urllib.parse.quote(fname)}"
        )
        cap_time = dt.datetime.now().strftime("%H:%M:%S")

        if not ch.get("online", True):
            captured_items.append(
                {
                    "nvr_id": nvr_id,
                    "nvr_name": nvr_name,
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

        prev_jpg = find_previous_snapshot(snapshots_dir, ch_num, nvr_id=nvr_id, nvr_folder=nvr_folder, exclude_dir=run_dir)
        try:
            snap_res = hv.capture_snapshot(ch_num, ch.get("stream_id"), out_jpg, camera_ip=ch.get("ip", ""))
        except TypeError:
            snap_res = hv.capture_snapshot(ch_num, ch.get("stream_id"), out_jpg)
        if not snap_res.get("ok"):
            captured_items.append(
                {
                    "nvr_id": nvr_id,
                    "nvr_name": nvr_name,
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
                "nvr_id": nvr_id,
                "nvr_name": nvr_name,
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

    report = {
        "ok": True,
        "demo_mode": False,
        "nvr_id": nvr_id,
        "nvr_name": nvr_name,
        "date": date_str,
        "slot": chosen_slot,
        "slot_folder": slot_folder,
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "host": nvr.get("host", ""),
        "error": None,
        "nvr_info": dev_info,
        "hdd": hdd_res.get("disks", []),
        "cameras": all_cams,
        "summary": {
            "total": len(all_cams),
            "ok": ok_count,
            "warning": warn_count,
            "offline": off_count,
        },
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (meta_run_dir / "report.md").write_text(_render_report_md(report), encoding="utf-8")
    return report


def run_capture(
    cfg: dict[str, Any],
    slot: str | None = None,
    channels_filter: list[int] | None = None,
    notify: bool = True,
    client: HikvisionClient | None = None,
    nvr_id: str | None = None,
) -> dict[str, Any]:
    """Capture snapshots for one or all configured NVRs into YYYY-MM-DD/<nvr_id>/<slot>/."""
    nvrs = get_nvrs(cfg)
    if not is_nvr_configured(cfg) and client is None:
        return {
            "ok": False,
            "error": "Регистраторы не настроены. Нажмите «+ Добавить NVR» в интерфейсе или выполните setup.",
        }

    if nvr_id:
        target = get_nvr_by_id(cfg, nvr_id)
        if not target:
            return {"ok": False, "error": f"Регистратор '{nvr_id}' не найден."}
        targets = [target]
    else:
        targets = [n for n in nvrs if str(n.get("host") or "").strip()]
        if not targets and client is not None:
            targets = [{"id": "nvr-1", "name": "Регистратор 1", "host": cfg.get("nvr", {}).get("host", "127.0.0.1")}]

    now = dt.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    chosen_slot = normalize_slot(slot, now)
    slot_folder = slot_folder_name(chosen_slot)
    snapshots_dir = resolve_snapshots_dir(cfg)
    meta_dir = resolve_meta_dir(cfg)
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    meta_dir.mkdir(parents=True, exist_ok=True)

    per_nvr_reports: dict[str, dict[str, Any]] = {}
    latest_multi_path = meta_dir / "latest_multi.json"
    if latest_multi_path.exists():
        try:
            old = json.loads(latest_multi_path.read_text(encoding="utf-8"))
            if isinstance(old, dict):
                per_nvr_reports = old
        except Exception:
            pass

    alert_lines: list[str] = []
    any_ok = False
    primary_rep: dict[str, Any] = {}

    for idx, nvr in enumerate(targets):
        rep = _run_capture_single(
            cfg,
            nvr,
            date_str=date_str,
            chosen_slot=chosen_slot,
            channels_filter=channels_filter if (nvr_id or idx == 0) else None,
            client=client if idx == 0 else None,
        )
        per_nvr_reports[nvr["id"]] = rep
        if idx == 0:
            primary_rep = rep
        if rep.get("ok"):
            any_ok = True
            cams = rep.get("cameras", [])
            probs = [c for c in cams if c["status"] != "ok"]
            bad_hdd = [d for d in rep.get("hdd", []) if not d.get("healthy", True)]
            if probs:
                names = ", ".join(f"CH{c['channel']:02d}" for c in probs[:4])
                if len(probs) > 4:
                    names += f" (+{len(probs) - 4})"
                alert_lines.append(f"{nvr['name']}: проблемы {len(probs)}/{len(cams)} ({names})")
            if bad_hdd:
                alert_lines.append(f"{nvr['name']}: ошибка HDD ({', '.join(d['name'] for d in bad_hdd)})")
        else:
            alert_lines.append(f"{nvr['name']} недоступен: {str(rep.get('error') or '')[:90]}")

    latest_multi_path.write_text(json.dumps(per_nvr_reports, ensure_ascii=False, indent=2), encoding="utf-8")
    if primary_rep:
        (meta_dir / "latest_status.json").write_text(json.dumps(primary_rep, ensure_ascii=False, indent=2), encoding="utf-8")

    keep_days = int(cfg.get("storage", {}).get("keep_days") or 60)
    prune_old_snapshots(snapshots_dir, keep_days)
    if meta_dir.resolve() != snapshots_dir.resolve():
        prune_old_snapshots(meta_dir, keep_days)

    if notify and cfg.get("notifications", {}).get("windows_toast", True):
        if alert_lines:
            send_windows_toast("Hikvision: обнаружены проблемы", " | ".join(alert_lines)[:220])
        elif cfg.get("notifications", {}).get("notify_on_ok", False):
            tot_ok = sum(r.get("summary", {}).get("ok", 0) for r in per_nvr_reports.values() if r.get("nvr_id") in {t["id"] for t in targets})
            send_windows_toast("Hikvision: снимки выполнены", f"Все {tot_ok} камер в норме ({date_str} {chosen_slot})")

    if len(targets) == 1:
        return primary_rep

    # Combined summary when capturing all NVRs
    all_cams: list[dict[str, Any]] = []
    all_hdd: list[dict[str, Any]] = []
    for t in targets:
        r = per_nvr_reports[t["id"]]
        all_cams.extend(r.get("cameras", []))
        all_hdd.extend(r.get("hdd", []))
    return {
        "ok": any_ok,
        "demo_mode": False,
        "nvr_id": "all",
        "nvr_name": f"Все регистраторы ({len(targets)})",
        "date": date_str,
        "slot": chosen_slot,
        "slot_folder": slot_folder,
        "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
        "host": ", ".join(t["host"] for t in targets),
        "error": None if any_ok else (primary_rep.get("error") or "Регистраторы недоступны"),
        "hdd": all_hdd,
        "cameras": all_cams,
        "per_nvr": {t["id"]: per_nvr_reports[t["id"]] for t in targets},
        "summary": {
            "total": len(all_cams),
            "ok": sum(1 for c in all_cams if c["status"] == "ok"),
            "warning": sum(1 for c in all_cams if c["status"] == "warning"),
            "offline": sum(1 for c in all_cams if c["status"] in ("offline", "error")),
        },
    }


def save_live_frame_photo(
    cfg: dict[str, Any],
    channel: int,
    frame_bytes: bytes,
    nvr_id: str | None = None,
    camera_name: str = "",
) -> dict[str, Any]:
    """Save a JPEG frame into snapshots/YYYY-MM-DD/<NVR_IP>/<Утро|Вечер>/ and update its meta report."""
    nvr = get_nvr_by_id(cfg, nvr_id)
    nid = nvr["id"] if nvr else (nvr_id or "nvr-1")
    nname = nvr["name"] if nvr else nid
    nfolder = _nvr_snap_folder(nvr, nid)
    now = dt.datetime.now()
    date_str = now.strftime("%Y-%m-%d")
    chosen_slot = normalize_slot(None, now)
    slot_folder = slot_folder_name(chosen_slot)
    ts_compact = now.strftime("%H%M%S")
    snap_dir = resolve_snapshots_dir(cfg)
    meta_dir = resolve_meta_dir(cfg)
    out_dir = snap_dir / date_str / nfolder / slot_folder
    meta_slot_dir = meta_dir / date_str / nid / chosen_slot
    out_dir.mkdir(parents=True, exist_ok=True)
    meta_slot_dir.mkdir(parents=True, exist_ok=True)
    ch_num = int(channel)
    fname = f"ch{ch_num:02d}_{ts_compact}.jpg"
    out_path = out_dir / fname
    out_path.write_bytes(frame_bytes)
    rel_url = (
        f"/snapshots/{date_str}/{urllib.parse.quote(nfolder)}"
        f"/{urllib.parse.quote(slot_folder)}/{urllib.parse.quote(fname)}"
    )

    # Maintain report.json in meta_dir so saved frames show up cleanly in UI without cluttering snapshots_dir
    rep_path = meta_slot_dir / "report.json"
    analysis = analyze_image(out_path, thresholds=cfg.get("analysis", {}))
    with _LIVE_REPORT_LOCK:
        rep: dict[str, Any] = {
            "ok": True,
            "demo_mode": False,
            "nvr_id": nid,
            "nvr_name": nname,
            "date": date_str,
            "slot": chosen_slot,
            "slot_folder": slot_folder,
            "timestamp": now.strftime("%Y-%m-%d %H:%M:%S"),
            "host": nvr.get("host", "") if nvr else "",
            "error": None,
            "hdd": [],
            "cameras": [],
            "summary": {"total": 0, "ok": 0, "warning": 0, "offline": 0},
        }
        if rep_path.exists():
            try:
                rep = json.loads(rep_path.read_text(encoding="utf-8"))
            except Exception:
                pass

        by_ch = {int(c["channel"]): c for c in rep.get("cameras", [])}
        by_ch[ch_num] = {
            "nvr_id": nid,
            "nvr_name": nname,
            "channel": ch_num,
            "stream_id": ch_num * 100 + 2,
            "name": camera_name or by_ch.get(ch_num, {}).get("name") or f"Канал {ch_num:02d}",
            "ip": by_ch.get(ch_num, {}).get("ip", ""),
            "online": True,
            "status": analysis["status"],
            "issues": analysis["issues"],
            "method": "live",
            "image_url": rel_url,
            "image_path": str(out_path),
            "captured_at": now.strftime("%H:%M:%S"),
            "metrics": {
                "width": analysis["width"],
                "height": analysis["height"],
                "mean_luma": analysis["mean_luma"],
                "std_luma": analysis["std_luma"],
                "frozen_diff": analysis["frozen_diff"],
            },
        }
        cams = [by_ch[k] for k in sorted(by_ch)]
        rep["timestamp"] = now.strftime("%Y-%m-%d %H:%M:%S")
        rep["cameras"] = cams
        rep["summary"] = {
            "total": len(cams),
            "ok": sum(1 for c in cams if c["status"] == "ok"),
            "warning": sum(1 for c in cams if c["status"] == "warning"),
            "offline": sum(1 for c in cams if c["status"] in ("offline", "error")),
        }
        rep_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "nvr_id": nid,
        "date": date_str,
        "slot": chosen_slot,
        "slot_folder": slot_folder,
        "path": str(out_path),
        "url": rel_url,
        "bytes": len(frame_bytes),
    }


def _collect_slots_in_dir(base_dir: Path) -> dict[str, dict[str, Any]]:
    slots: dict[str, dict[str, Any]] = {}
    for slot_name in VALID_SLOTS:
        sp = base_dir / slot_name
        rep_file = sp / "report.json"
        if sp.is_dir() and rep_file.exists():
            try:
                rep = json.loads(rep_file.read_text(encoding="utf-8"))
                summ = rep.get("summary", {})
                slots[slot_name] = {
                    "total": int(summ.get("total", 0)),
                    "ok": int(summ.get("ok", 0)),
                    "problems": int(summ.get("warning", 0)) + int(summ.get("offline", 0)),
                    "timestamp": rep.get("timestamp", ""),
                }
            except Exception:
                slots[slot_name] = {"total": 0, "ok": 0, "problems": 0, "timestamp": ""}
    return slots


def list_archive_dates(snapshots_dir: Path, nvr_id: str | None = None) -> list[dict[str, Any]]:
    if not snapshots_dir.exists():
        return []
    entries: list[dict[str, Any]] = []
    for d in sorted(snapshots_dir.iterdir(), key=lambda p: p.name, reverse=True):
        if not d.is_dir() or not _DATE_RE.match(d.name):
            continue
        merged_slots: dict[str, dict[str, Any]] = {}
        if nvr_id and nvr_id != "all":
            if (d / nvr_id).is_dir():
                merged_slots = _collect_slots_in_dir(d / nvr_id)
            else:
                # Backward compatibility with flat YYYY-MM-DD/<slot>
                merged_slots = _collect_slots_in_dir(d)
        else:
            # Combine across all NVR subdirs + flat legacy layout
            sub_nvr_dirs = [p for p in d.iterdir() if p.is_dir() and p.name not in _NON_NVR_DIRS]
            if sub_nvr_dirs:
                for nd in sub_nvr_dirs:
                    for sn, info in _collect_slots_in_dir(nd).items():
                        cur = merged_slots.setdefault(sn, {"total": 0, "ok": 0, "problems": 0, "timestamp": ""})
                        cur["total"] += info["total"]
                        cur["ok"] += info["ok"]
                        cur["problems"] += info["problems"]
                        if info["timestamp"] > cur["timestamp"]:
                            cur["timestamp"] = info["timestamp"]
            else:
                merged_slots = _collect_slots_in_dir(d)

        if merged_slots:
            entries.append({"date": d.name, "slots": merged_slots})
    return entries


def load_run(snapshots_dir: Path, date_str: str, slot: str, nvr_id: str | None = None) -> dict[str, Any] | None:
    slot_key = {"утро": "morning", "вечер": "evening"}.get(str(slot or "").strip().lower(), str(slot or "").strip().lower())
    if not _DATE_RE.match(date_str) or slot_key not in VALID_SLOTS:
        return None
    slot = slot_key
    date_dir = snapshots_dir / date_str
    if not date_dir.is_dir():
        return None

    if nvr_id and nvr_id != "all":
        for cand in (date_dir / nvr_id / slot / "report.json", date_dir / slot / "report.json"):
            if cand.exists():
                try:
                    return json.loads(cand.read_text(encoding="utf-8"))
                except Exception:
                    return None
        return None

    sub_nvr_dirs = sorted([p for p in date_dir.iterdir() if p.is_dir() and p.name not in _NON_NVR_DIRS], key=lambda p: p.name)
    if not sub_nvr_dirs:
        flat = date_dir / slot / "report.json"
        if flat.exists():
            try:
                return json.loads(flat.read_text(encoding="utf-8"))
            except Exception:
                return None
        return None

    all_cams: list[dict[str, Any]] = []
    all_hdd: list[dict[str, Any]] = []
    hosts: list[str] = []
    latest_ts = ""
    demo_mode = False
    for nd in sub_nvr_dirs:
        rep_file = nd / slot / "report.json"
        if not rep_file.exists():
            continue
        try:
            rep = json.loads(rep_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        demo_mode = demo_mode or bool(rep.get("demo_mode"))
        if rep.get("host"):
            hosts.append(str(rep["host"]))
        if rep.get("timestamp", "") > latest_ts:
            latest_ts = rep["timestamp"]
        all_cams.extend(rep.get("cameras", []))
        all_hdd.extend(rep.get("hdd", []))

    if not all_cams:
        return None
    return {
        "ok": True,
        "demo_mode": demo_mode,
        "nvr_id": "all",
        "nvr_name": f"Все регистраторы ({len(sub_nvr_dirs)})",
        "date": date_str,
        "slot": slot,
        "timestamp": latest_ts,
        "host": ", ".join(hosts),
        "error": None,
        "hdd": all_hdd,
        "cameras": all_cams,
        "summary": {
            "total": len(all_cams),
            "ok": sum(1 for c in all_cams if c["status"] == "ok"),
            "warning": sum(1 for c in all_cams if c["status"] == "warning"),
            "offline": sum(1 for c in all_cams if c["status"] in ("offline", "error")),
        },
    }
