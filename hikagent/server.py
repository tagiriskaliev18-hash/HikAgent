"""Local-only Multi-NVR HTTP dashboard, Live MJPEG proxy & REST API server (127.0.0.1)."""

from __future__ import annotations

import json
import mimetypes
import queue
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent import HikvisionAgent, list_ollama_models
from .capture import VALID_SLOTS, list_archive_dates, load_run, normalize_slot, run_capture, save_live_frame_photo
from .config import (
    BASE_DIR,
    cfg_for_nvr,
    get_nvr_by_id,
    get_nvrs,
    is_nvr_configured,
    load_config,
    mask_config,
    normalize_nvr,
    resolve_meta_dir,
    resolve_snapshots_dir,
    save_config,
)
from .demo import DEMO_NVRS, ensure_demo_archive
from .hikvision import HikvisionClient, open_nvr_ie, probe_nvr_ports
from .notifier import send_windows_toast
from .rtsp_stream import (
    GLOBAL_ARCHIVE_PLAYER,
    GLOBAL_RTSP_HUB,
    MSG_EOF,
    MSG_ERROR,
    MSG_HEARTBEAT,
    build_continuous_playback_path,
    pack_mux_packet,
    shift_playback_path_starttime,
)
from .scheduler import get_tasks_status, install_tasks, remove_tasks

WEB_DIR = BASE_DIR / "web"

_EXTRA_MIMES = {
    ".woff2": "font/woff2",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


_CLIENT_CACHE_LOCK = threading.Lock()
_CLIENT_CACHE: dict[tuple[Any, ...], HikvisionClient] = {}
_REC_CACHE_LOCK = threading.Lock()
_REC_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_REC_CACHE_TTL = 60.0
_ARCH_DATES_CACHE_LOCK = threading.Lock()
_ARCH_DATES_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ARCH_DATES_TTL = 60.0
_ARCH_GRID_CACHE_LOCK = threading.Lock()
_ARCH_GRID_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ARCH_GRID_TTL = 45.0


def _get_cached_client(cfg: dict[str, Any], nvr: dict[str, Any]) -> HikvisionClient:
    """Reuse persistent Keep-Alive & Digest-nonce HikvisionClient per NVR for high-FPS live frames."""
    ov_sig = json.dumps(nvr.get("channel_overrides") or {}, sort_keys=True, ensure_ascii=False)
    key = (
        nvr.get("id"),
        nvr.get("host"),
        int(nvr.get("port") or 80),
        bool(nvr.get("use_https", False)),
        nvr.get("username"),
        nvr.get("password"),
        nvr.get("snapshot_stream"),
        ov_sig,
    )
    with _CLIENT_CACHE_LOCK:
        hv = _CLIENT_CACHE.get(key)
        if hv is None:
            if len(_CLIENT_CACHE) > 24:
                _CLIENT_CACHE.clear()
            hv = HikvisionClient(cfg_for_nvr(cfg, nvr))
            _CLIENT_CACHE[key] = hv
        return hv


def _query_live_nvr_snapshot_state(cfg: dict[str, Any], nvr: dict[str, Any]) -> dict[str, Any]:
    hv = HikvisionClient(cfg_for_nvr(cfg, nvr))
    dev = hv.get_device_info(timeout=5)
    ch_res = hv.list_channels(timeout=5)
    hdd_res = hv.get_hdd_status(timeout=5)
    cams = [
        {
            "nvr_id": nvr["id"],
            "nvr_name": nvr["name"],
            "channel": c["channel"],
            "stream_id": c["stream_id"],
            "name": c["name"],
            "ip": c.get("ip", ""),
            "online": c["online"],
            "status": "ok" if c["online"] else "offline",
            "issues": [] if c["online"] else [f"Оффлайн ({c.get('raw_status', '')})"],
            "method": "none",
            "image_url": "",
            "captured_at": "",
            "metrics": {"width": 0, "height": 0, "mean_luma": None, "std_luma": None, "frozen_diff": None},
        }
        for c in ch_res.get("channels", [])
    ]
    nvr_ok = bool(dev.get("ok") or ch_res.get("ok"))
    return {
        "ok": nvr_ok,
        "demo_mode": False,
        "nvr_id": nvr["id"],
        "nvr_name": nvr["name"],
        "date": "",
        "slot": "",
        "timestamp": "",
        "host": nvr.get("host", ""),
        "error": None if nvr_ok else (dev.get("error") or ch_res.get("error")),
        "nvr_info": dev,
        "hdd": hdd_res.get("disks", []),
        "cameras": cams,
        "summary": {
            "total": len(cams),
            "ok": sum(1 for c in cams if c["status"] == "ok"),
            "warning": 0,
            "offline": sum(1 for c in cams if c["status"] != "ok"),
        },
    }


def _build_state_payload(cfg_path: Path | None = None, selected_nvr: str = "all") -> dict[str, Any]:
    cfg = load_config(cfg_path)
    snap_dir = resolve_snapshots_dir(cfg)
    meta_dir = resolve_meta_dir(cfg)
    configured = is_nvr_configured(cfg)
    nvrs = get_nvrs(cfg)

    nvr_cards: list[dict[str, Any]] = []
    if configured:
        multi_file = meta_dir / "latest_multi.json"
        cached: dict[str, Any] = {}
        if multi_file.exists():
            try:
                raw_m = json.loads(multi_file.read_text(encoding="utf-8"))
                if isinstance(raw_m, dict):
                    cached = raw_m
            except Exception:
                pass
        # Fallback to single legacy latest_status.json if present
        if not cached and (meta_dir / "latest_status.json").exists() and nvrs:
            try:
                legacy = json.loads((meta_dir / "latest_status.json").read_text(encoding="utf-8"))
                legacy.setdefault("nvr_id", nvrs[0]["id"])
                legacy.setdefault("nvr_name", nvrs[0]["name"])
                for c in legacy.get("cameras", []):
                    c.setdefault("nvr_id", nvrs[0]["id"])
                    c.setdefault("nvr_name", nvrs[0]["name"])
                cached[nvrs[0]["id"]] = legacy
            except Exception:
                pass

        per_nvr_runs: dict[str, dict[str, Any]] = {}
        for nvr in nvrs:
            nid = nvr["id"]
            rep = cached.get(nid)
            if (
                not rep
                or (not rep.get("ok") and not rep.get("cameras"))
                or (rep.get("host") and rep.get("host") != nvr.get("host"))
            ):
                rep = _query_live_nvr_snapshot_state(cfg, nvr)
            else:
                rep.setdefault("nvr_id", nid)
                rep.setdefault("nvr_name", nvr["name"])
                for c in rep.get("cameras", []):
                    c.setdefault("nvr_id", nid)
                    c.setdefault("nvr_name", nvr["name"])
            per_nvr_runs[nid] = rep
            summ = rep.get("summary", {})
            nvr_cards.append(
                {
                    "id": nid,
                    "name": nvr["name"],
                    "host": nvr["host"],
                    "port": nvr["port"],
                    "use_https": nvr["use_https"],
                    "ok": bool(rep.get("ok")),
                    "total": int(summ.get("total", 0)),
                    "problems": int(summ.get("warning", 0)) + int(summ.get("offline", 0)),
                }
            )

        active_id = selected_nvr if (selected_nvr == "all" or selected_nvr in per_nvr_runs) else ("all" if len(nvrs) > 1 else nvrs[0]["id"])
        if active_id != "all" and active_id in per_nvr_runs:
            run_data = per_nvr_runs[active_id]
        else:
            all_cams: list[dict[str, Any]] = []
            all_hdd: list[dict[str, Any]] = []
            hosts: list[str] = []
            latest_ts = ""
            latest_date = ""
            latest_slot = ""
            any_ok = False
            for nvr in nvrs:
                r = per_nvr_runs[nvr["id"]]
                any_ok = any_ok or bool(r.get("ok"))
                if r.get("host"):
                    hosts.append(str(r["host"]))
                if r.get("timestamp", "") > latest_ts:
                    latest_ts = r["timestamp"]
                    latest_date = r.get("date", "")
                    latest_slot = r.get("slot", "")
                all_cams.extend(r.get("cameras", []))
                all_hdd.extend(r.get("hdd", []))
            run_data = {
                "ok": any_ok,
                "demo_mode": False,
                "nvr_id": "all",
                "nvr_name": f"Все регистраторы ({len(nvrs)})",
                "date": latest_date,
                "slot": latest_slot,
                "timestamp": latest_ts,
                "host": ", ".join(hosts),
                "error": None if any_ok else "Нет связи с регистраторами",
                "hdd": all_hdd,
                "cameras": all_cams,
                "summary": {
                    "total": len(all_cams),
                    "ok": sum(1 for c in all_cams if c["status"] == "ok"),
                    "warning": sum(1 for c in all_cams if c["status"] == "warning"),
                    "offline": sum(1 for c in all_cams if c["status"] in ("offline", "error")),
                },
            }
        dates = list_archive_dates(meta_dir, nvr_id=active_id)
    else:
        active_id = selected_nvr if selected_nvr in {d["id"] for d in DEMO_NVRS} else "all"
        run_data = ensure_demo_archive(snap_dir, nvr_id=None if active_id == "all" else active_id)
        for d in DEMO_NVRS:
            r_d = ensure_demo_archive(snap_dir, nvr_id=d["id"])
            s_d = r_d.get("summary", {})
            nvr_cards.append(
                {
                    "id": d["id"],
                    "name": d["name"],
                    "host": d["host"],
                    "port": 80,
                    "use_https": False,
                    "ok": True,
                    "total": int(s_d.get("total", 0)),
                    "problems": int(s_d.get("warning", 0)) + int(s_d.get("offline", 0)),
                }
            )
        dates = list_archive_dates(snap_dir / "_demo", nvr_id=active_id)

    llm_cfg = cfg.get("llm", {})
    provider = str(llm_cfg.get("provider") or "ollama")
    ollama_info = (
        list_ollama_models(llm_cfg.get("ollama_url", "http://127.0.0.1:11434"))
        if provider == "ollama"
        else {"online": bool(llm_cfg.get("api_base")), "models": []}
    )
    return {
        "ok": True,
        "configured": configured,
        "demo_mode": not configured,
        "nvrs": nvr_cards,
        "active_nvr": active_id,
        "run": run_data,
        "dates": dates,
        "schedule": {
            "config": cfg.get("schedule", {}),
            "tasks": get_tasks_status(),
        },
        "llm": {
            "provider": provider,
            "model": llm_cfg.get("model", "huihui_ai/qwen3-abliterated:8b"),
            "online": ollama_info["online"],
            "available_models": ollama_info["models"],
        },
    }


def _build_recording_payload(
    cfg_path: Path | None = None,
    selected_nvr: str = "all",
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Check whether cameras are actually recording video into NVR HDD archive (cached 60s per NVR)."""
    cfg = load_config(cfg_path)
    configured = is_nvr_configured(cfg)
    now_mono = time.monotonic()

    if not configured:
        snap_dir = resolve_snapshots_dir(cfg)
        rep = ensure_demo_archive(snap_dir, nvr_id=selected_nvr if selected_nvr != "all" else None)
        channels: list[dict[str, Any]] = []
        by_key: dict[str, dict[str, Any]] = {}
        now_t = time.strftime("%H:%M")
        for idx, c in enumerate(rep.get("cameras", [])):
            nid = c.get("nvr_id") or "demo-office"
            ch = int(c["channel"])
            online = c.get("online", True) and c.get("status") != "offline"
            # In demo mode show 1 online camera intentionally NOT recording so UI alert can be previewed
            if not online:
                st = "not_recording"
                note = "Канал оффлайн — запись не ведётся"
            elif idx == 2:
                st = "not_recording"
                note = "Нет записей в архиве за 24ч (проверьте расписание/HDD)"
            else:
                st = "recording"
                note = f"Запись в архив идёт (до {now_t})"
            item = {
                "nvr_id": nid,
                "nvr_name": c.get("nvr_name") or nid,
                "host": "demo",
                "channel": ch,
                "name": c.get("name") or f"Камера {ch:02d}",
                "ip": c.get("ip", ""),
                "online": bool(online),
                "status": st,
                "online_not_recording": bool(online and st == "not_recording"),
                "segments": 4 if st == "recording" else 0,
                "last_end": f"{time.strftime('%Y-%m-%d')} {now_t}:00" if st == "recording" else "",
                "minutes_ago": 0 if st == "recording" else None,
                "note": note,
            }
            channels.append(item)
            by_key[f"{nid}:{ch}"] = item
        return {
            "ok": True,
            "demo_mode": True,
            "checked_at": time.strftime("%H:%M:%S"),
            "channels": channels,
            "by_key": by_key,
            "summary": {
                "total": len(channels),
                "recording": sum(1 for x in channels if x["status"] == "recording"),
                "idle": sum(1 for x in channels if x["status"] == "idle"),
                "not_recording": sum(1 for x in channels if x["status"] == "not_recording"),
                "unknown": 0,
                "online_not_recording": sum(1 for x in channels if x["online_not_recording"]),
            },
        }

    nvrs = get_nvrs(cfg)
    if selected_nvr and selected_nvr != "all":
        target = get_nvr_by_id(cfg, selected_nvr)
        targets = [target] if target else []
    else:
        targets = [n for n in nvrs if str(n.get("host") or "").strip()]

    all_channels: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    any_ok = False
    checked_at = time.strftime("%H:%M:%S")
    errors: list[str] = []

    def _fetch_one_nvr(nvr: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        nid = nvr["id"]
        cache_key = f"{nid}:{nvr.get('host')}:{nvr.get('port', 80)}"
        nvr_res: dict[str, Any] | None = None
        if not force_refresh:
            with _REC_CACHE_LOCK:
                hit = _REC_CACHE.get(cache_key)
                if hit and (now_mono - hit[0]) < _REC_CACHE_TTL:
                    nvr_res = hit[1]
        if nvr_res is None:
            hv = _get_cached_client(cfg, nvr)
            nvr_res = hv.check_archive_recording(window_hours=24, active_threshold_min=15, timeout=5)
            with _REC_CACHE_LOCK:
                _REC_CACHE[cache_key] = (now_mono, nvr_res)
        return nvr, nvr_res

    if len(targets) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
            fetched = list(pool.map(_fetch_one_nvr, targets))
    else:
        fetched = [_fetch_one_nvr(t) for t in targets]

    for nvr, nvr_res in fetched:
        nid = nvr["id"]
        if nvr_res.get("ok"):
            any_ok = True
        elif nvr_res.get("error"):
            errors.append(f"{nvr['name']}: {nvr_res['error']}")
        if nvr_res.get("checked_at"):
            checked_at = str(nvr_res["checked_at"])
        for ch_item in nvr_res.get("channels") or []:
            enriched = {
                **ch_item,
                "nvr_id": nid,
                "nvr_name": nvr["name"],
                "host": nvr.get("host", ""),
            }
            all_channels.append(enriched)
            by_key[f"{nid}:{int(ch_item['channel'])}"] = enriched

    return {
        "ok": any_ok or not targets,
        "demo_mode": False,
        "checked_at": checked_at,
        "error": "; ".join(errors) if errors and not any_ok else None,
        "channels": all_channels,
        "by_key": by_key,
        "summary": {
            "total": len(all_channels),
            "recording": sum(1 for x in all_channels if x["status"] == "recording"),
            "idle": sum(1 for x in all_channels if x["status"] == "idle"),
            "not_recording": sum(1 for x in all_channels if x["status"] == "not_recording"),
            "unknown": sum(1 for x in all_channels if x["status"] == "unknown"),
            "online_not_recording": sum(1 for x in all_channels if x.get("online_not_recording")),
        },
    }


def _build_demo_archive_dates(year: int, month: int) -> dict[str, Any]:
    import datetime as dt

    today = dt.date.today()
    dates: list[dict[str, Any]] = []
    # Populate up to 10 recent days in requested month
    for day in range(1, 32):
        try:
            d = dt.date(year, month, day)
        except ValueError:
            continue
        if d > today:
            continue
        if (today - d).days <= 12:
            dates.append({"date": d.isoformat(), "day": day, "record_type": "timing"})
    dates.sort(key=lambda x: x["date"], reverse=True)
    return {"ok": True, "demo_mode": True, "year": year, "month": month, "dates": dates, "source": "demo", "error": None}


def _build_demo_archive_segments(channel: int, date_str: str) -> dict[str, Any]:
    """Realistic demo segments (with a gap 10:30-11:15 and motion clip) for UI testing without NVR."""
    raw = [
        ("00:00:00", "04:00:00", "timing", "Непрерывная", 940.2),
        ("04:00:00", "08:00:00", "timing", "Непрерывная", 982.5),
        ("08:00:00", "10:30:00", "timing", "Непрерывная", 615.0),
        ("11:15:00", "11:42:30", "motion", "Движение", 118.4),
        ("11:45:00", "14:00:00", "timing", "Непрерывная", 540.8),
        ("14:00:00", "16:15:00", "timing", "Непрерывная", 522.1),
    ]
    segs: list[dict[str, Any]] = []
    tot_dur = 0
    for idx, (s_hms, e_hms, rtype, rlbl, sz_mb) in enumerate(raw):
        sh, sm, ss = [int(x) for x in s_hms.split(":")]
        eh, em, es = [int(x) for x in e_hms.split(":")]
        s_sec = sh * 3600 + sm * 60 + ss
        e_sec = eh * 3600 + em * 60 + es
        dur = max(1, e_sec - s_sec)
        tot_dur += dur
        compact_d = date_str.replace("-", "")
        segs.append(
            {
                "id": f"demo_{channel}_{idx}",
                "channel": int(channel),
                "track_id": int(channel) * 100 + 1,
                "start_local": f"{date_str} {s_hms}",
                "end_local": f"{date_str} {e_hms}",
                "start_hms": s_hms,
                "end_hms": e_hms,
                "raw_start": f"{date_str}T{s_hms}Z",
                "raw_end": f"{date_str}T{e_hms}Z",
                "raw_shift_sec": 0,
                "start_sec": s_sec,
                "end_sec": e_sec,
                "duration_sec": dur,
                "timeline_left_pct": round(s_sec / 864.0, 3),
                "timeline_width_pct": round(max(0.25, dur / 864.0), 3),
                "record_type": rtype,
                "record_label": rlbl,
                "size_bytes": int(sz_mb * 1024 * 1024),
                "size_mb": sz_mb,
                "playback_path": f"/Streaming/tracks/{int(channel) * 100 + 1}/?starttime={compact_d}T{s_hms.replace(':', '')}Z&endtime={compact_d}T{e_hms.replace(':', '')}Z",
            }
        )
    return {
        "ok": True,
        "demo_mode": True,
        "channel": int(channel),
        "date": date_str,
        "nvr_time": f"{date_str} {time.strftime('%H:%M:%S')}",
        "raw_shift_sec": 0,
        "total_duration_sec": tot_dur,
        "count": len(segs),
        "segments": segs,
        "merged_bars": HikvisionClient.merge_continuous_bars(segs, gap_tolerance_sec=15),
        "has_timing": True,
        "has_motion": True,
        "error": None,
    }


def _build_demo_archive_grid_summary(cfg: dict[str, Any], selected_nvr: str, date_str: str) -> dict[str, Any]:
    snap_dir = resolve_snapshots_dir(cfg)
    rep = ensure_demo_archive(snap_dir, nvr_id=selected_nvr if selected_nvr != "all" else None)
    per_key: dict[str, dict[str, Any]] = {}
    all_segs: list[dict[str, Any]] = []
    for c in rep.get("cameras", []):
        nid = c.get("nvr_id") or "demo-office"
        ch = int(c["channel"])
        item = _build_demo_archive_segments(ch, date_str)
        item["nvr_id"] = nid
        per_key[f"{nid}:{ch}"] = item
        all_segs.extend(item["segments"])
    combined = HikvisionClient.merge_continuous_bars([{**s, "record_type": "timing"} for s in all_segs], gap_tolerance_sec=20)
    return {
        "ok": True,
        "demo_mode": True,
        "date": date_str,
        "per_key": per_key,
        "shifts_by_nvr": {},
        "combined_bars": combined,
        "total_segments": len(all_segs),
        "error": None,
    }


def _parse_nvr_and_channel(tail: str) -> tuple[str | None, int | None]:
    parts = [p for p in tail.strip("/").split("/") if p]
    if len(parts) == 1 and parts[0].isdigit():
        return None, int(parts[0])
    if len(parts) >= 2 and parts[1].isdigit():
        return urllib.parse.unquote(parts[0]), int(parts[1])
    return None, None


def make_handler(cfg_path: Path | None = None, web_dir: Path | None = None):
    resolved_web = (web_dir or WEB_DIR).resolve()

    class HikHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_bytes(self, code: int, body: bytes, content_type: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            cache_ctrl = "public, max-age=86400" if content_type in ("font/woff2", "image/x-icon") else "no-store, no-cache, must-revalidate"
            self.send_header("Cache-Control", cache_ctrl)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, code: int, obj: Any) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8")

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > 2 * 1024 * 1024:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}

        def _serve_safe_file(self, root_dir: Path, rel_path: str) -> None:
            clean = urllib.parse.unquote(rel_path).lstrip("/\\")
            if not clean:
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            candidate = (root_dir / clean).resolve()
            root_resolved = root_dir.resolve()
            if not candidate.is_relative_to(root_resolved):
                self._send_json(403, {"ok": False, "error": "Forbidden"})
                return
            if not candidate.exists() or not candidate.is_file():
                self._send_json(404, {"ok": False, "error": "Not found"})
                return
            mime = _EXTRA_MIMES.get(candidate.suffix.lower()) or mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
            self._send_bytes(200, candidate.read_bytes(), mime)

        def _stream_live_mux(self, cams_param: str, stream: str) -> None:
            """Stream real-time 25 FPS H.264/H.265 Access Units for multiple cameras over 1 HTTP connection."""
            cfg = load_config(cfg_path)
            raw_items = [x.strip() for x in (cams_param or "").split(",") if x.strip()][:32]
            if not raw_items:
                self._send_json(400, {"ok": False, "error": "Missing cams parameter"})
                return

            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()

            if not is_nvr_configured(cfg):
                try:
                    for idx in range(len(raw_items)):
                        self.wfile.write(pack_mux_packet(MSG_ERROR, idx, 0, 0, b"DEMO"))
                    self.wfile.flush()
                except OSError:
                    pass
                return

            out_q: queue.Queue[tuple[int, int, int, int, bytes]] = queue.Queue(maxsize=1024)
            active_subs: list[tuple[Any, Any]] = []
            try:
                self.wfile.write(pack_mux_packet(MSG_HEARTBEAT, 0, 0, 0, b""))
                self.wfile.flush()

                for idx, item in enumerate(raw_items):
                    if ":" in item:
                        nid, ch_s = item.rsplit(":", 1)
                    else:
                        nid, ch_s = "", item
                    if not ch_s.isdigit():
                        self.wfile.write(pack_mux_packet(MSG_ERROR, idx, 0, 0, b"Invalid channel"))
                        continue
                    nvr = get_nvr_by_id(cfg, nid or None)
                    if not nvr:
                        self.wfile.write(pack_mux_packet(MSG_ERROR, idx, 0, 0, b"NVR not found"))
                        continue
                    worker, sub = GLOBAL_RTSP_HUB.subscribe(nvr, int(ch_s), stream, idx, out_q)
                    active_subs.append((worker, sub))
                self.wfile.flush()

                while True:
                    try:
                        msg_type, cam_idx, flags, ts_ms, payload = out_q.get(timeout=2.0)
                        pkt = pack_mux_packet(msg_type, cam_idx, flags, ts_ms, payload)
                    except queue.Empty:
                        pkt = pack_mux_packet(MSG_HEARTBEAT, 0, 0, 0, b"")
                    self.wfile.write(pkt)
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                for worker, sub in active_subs:
                    try:
                        worker.unsubscribe(sub)
                    except Exception:
                        pass

        def _stream_live_mjpeg(
            self,
            nvr_id: str | None,
            channel: int,
            stream: str,
            fps: float,
            save_photo: bool = False,
            camera_ip: str = "",
            camera_name: str = "",
        ) -> None:
            cfg = load_config(cfg_path)
            if not is_nvr_configured(cfg):
                snap_root = resolve_snapshots_dir(cfg)
                rep = ensure_demo_archive(snap_root, nvr_id=nvr_id)
                cam = next((c for c in rep.get("cameras", []) if int(c["channel"]) == channel), None)
                if not cam or not cam.get("image_path"):
                    self._send_json(404, {"ok": False, "error": "Demo camera not found"})
                    return
                raw = Path(cam["image_path"]).read_bytes()
                ctype = "image/svg+xml" if str(cam["image_path"]).endswith(".svg") else "image/jpeg"
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    for _ in range(3):
                        header = f"--frame\r\nContent-Type: {ctype}\r\nContent-Length: {len(raw)}\r\n\r\n".encode("ascii")
                        self.wfile.write(header + raw + b"\r\n")
                        self.wfile.flush()
                        time.sleep(0.35)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                return

            nvr = get_nvr_by_id(cfg, nvr_id)
            if not nvr:
                self._send_json(404, {"ok": False, "error": f"Регистратор '{nvr_id}' не найден"})
                return

            hv = _get_cached_client(cfg, nvr)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            gen = hv.iter_mjpeg_frames(channel, stream=stream, target_fps=fps, camera_ip=camera_ip)
            saved_once = False
            try:
                for frame in gen:
                    if save_photo and not saved_once:
                        try:
                            save_live_frame_photo(cfg, channel, frame, nvr_id=nvr["id"], camera_name=camera_name)
                        except Exception:
                            pass
                        saved_once = True
                    header = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n".encode("ascii")
                    self.wfile.write(header + frame + b"\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                pass
            finally:
                try:
                    gen.close()
                except Exception:
                    pass

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._serve_safe_file(resolved_web, "index.html")
                return
            if path in ("/styles.css", "/app.js", "/icon.ico") or path.startswith("/fonts/"):
                self._serve_safe_file(resolved_web, path)
                return
            if path.startswith("/snapshots/"):
                cfg = load_config(cfg_path)
                snap_root = resolve_snapshots_dir(cfg)
                self._serve_safe_file(snap_root, path[len("/snapshots/"):])
                return

            if path.startswith("/api/live-frame/"):
                nvr_id, ch = _parse_nvr_and_channel(path[len("/api/live-frame/"):])
                if ch is None:
                    self._send_json(400, {"ok": False, "error": "Invalid channel"})
                    return
                stream = (qs.get("stream", ["sub"])[0]).strip().lower()
                if stream not in ("sub", "main"):
                    stream = "sub"
                save_flag = (qs.get("save", ["0"])[0]).strip() in ("1", "true", "yes")
                cam_ip = (qs.get("ip", [""])[0]).strip()
                cam_name = (qs.get("name", [""])[0]).strip()
                cfg = load_config(cfg_path)
                if not is_nvr_configured(cfg):
                    snap_root = resolve_snapshots_dir(cfg)
                    rep = ensure_demo_archive(snap_root, nvr_id=nvr_id)
                    cam = next((c for c in rep.get("cameras", []) if int(c["channel"]) == ch), None)
                    if not cam or not cam.get("image_path"):
                        self._send_json(404, {"ok": False, "error": "Demo camera not found"})
                        return
                    p = Path(cam["image_path"])
                    ctype = "image/svg+xml" if p.suffix.lower() == ".svg" else "image/jpeg"
                    self._send_bytes(200, p.read_bytes(), ctype)
                    return
                nvr = get_nvr_by_id(cfg, nvr_id)
                if not nvr:
                    self._send_json(404, {"ok": False, "error": "NVR not found"})
                    return
                frame, err = _get_cached_client(cfg, nvr).fetch_live_jpeg(ch, stream=stream, timeout=6, camera_ip=cam_ip)
                if not frame:
                    self._send_json(502, {"ok": False, "error": err or "Live frame unavailable"})
                    return
                if save_flag:
                    try:
                        save_live_frame_photo(cfg, ch, frame, nvr_id=nvr["id"], camera_name=cam_name)
                    except Exception:
                        pass
                self._send_bytes(200, frame, "image/jpeg")
                return

            if path == "/api/live-mux":
                cams_param = (qs.get("cams", [""])[0]).strip()
                stream = (qs.get("stream", ["sub"])[0]).strip().lower()
                if stream not in ("sub", "main"):
                    stream = "sub"
                self._stream_live_mux(cams_param, stream)
                return

            if path.startswith("/api/live/"):
                nvr_id, ch = _parse_nvr_and_channel(path[len("/api/live/"):])
                if ch is None:
                    self._send_json(400, {"ok": False, "error": "Invalid channel"})
                    return
                stream = (qs.get("stream", ["sub"])[0]).strip().lower()
                if stream not in ("sub", "main"):
                    stream = "sub"
                save_photo = (qs.get("save_photo", ["0"])[0]).strip() in ("1", "true", "yes")
                cam_ip = (qs.get("ip", [""])[0]).strip()
                cam_name = (qs.get("name", [""])[0]).strip()
                try:
                    fps = float(qs.get("fps", ["6"])[0])
                except ValueError:
                    fps = 6.0
                self._stream_live_mjpeg(
                    nvr_id=nvr_id,
                    channel=ch,
                    stream=stream,
                    fps=max(1.0, min(fps, 15.0)),
                    save_photo=save_photo,
                    camera_ip=cam_ip,
                    camera_name=cam_name,
                )
                return

            if path == "/api/state":
                sel_nvr = (qs.get("nvr", ["all"])[0]).strip() or "all"
                self._send_json(200, _build_state_payload(cfg_path, selected_nvr=sel_nvr))
                return

            if path == "/api/recording":
                sel_nvr = (qs.get("nvr", ["all"])[0]).strip() or "all"
                force = (qs.get("refresh", ["0"])[0]).strip() in ("1", "true", "yes")
                self._send_json(200, _build_recording_payload(cfg_path, selected_nvr=sel_nvr, force_refresh=force))
                return

            if path == "/api/archive/dates":
                import datetime as dt

                cfg = load_config(cfg_path)
                nvr_id = (qs.get("nvr", [""])[0]).strip() or None
                ch_s = (qs.get("channel", ["1"])[0]).strip()
                ch = int(ch_s) if ch_s.isdigit() else 1
                today = dt.date.today()
                year_s = (qs.get("year", [str(today.year)])[0]).strip()
                month_s = (qs.get("month", [str(today.month)])[0]).strip()
                year = int(year_s) if year_s.isdigit() else today.year
                month = int(month_s) if month_s.isdigit() and 1 <= int(month_s) <= 12 else today.month
                force = (qs.get("refresh", ["0"])[0]).strip() in ("1", "true", "yes")

                if not is_nvr_configured(cfg):
                    self._send_json(200, _build_demo_archive_dates(year, month))
                    return
                nvr = get_nvr_by_id(cfg, None if nvr_id == "all" else nvr_id)
                if not nvr:
                    self._send_json(404, {"ok": False, "error": "Регистратор не найден", "dates": []})
                    return
                ckey = f"{nvr['id']}:{ch}:{year:04d}-{month:02d}"
                now_m = time.monotonic()
                if not force:
                    with _ARCH_DATES_CACHE_LOCK:
                        hit = _ARCH_DATES_CACHE.get(ckey)
                        if hit and (now_m - hit[0]) < _ARCH_DATES_TTL:
                            self._send_json(200, hit[1])
                            return
                hv = _get_cached_client(cfg, nvr)
                res = hv.get_archive_dates_for_month(ch, year, month, timeout=6)
                res["nvr_id"] = nvr["id"]
                res["channel"] = ch
                res["demo_mode"] = False
                if res.get("ok"):
                    with _ARCH_DATES_CACHE_LOCK:
                        _ARCH_DATES_CACHE[ckey] = (now_m, res)
                self._send_json(200, res)
                return

            if path == "/api/archive/segments":
                import datetime as dt

                cfg = load_config(cfg_path)
                nvr_id = (qs.get("nvr", [""])[0]).strip() or None
                ch_s = (qs.get("channel", ["1"])[0]).strip()
                ch = int(ch_s) if ch_s.isdigit() else 1
                date_s = (qs.get("date", [dt.date.today().isoformat()])[0]).strip()

                if not is_nvr_configured(cfg):
                    self._send_json(200, _build_demo_archive_segments(ch, date_s))
                    return
                nvr = get_nvr_by_id(cfg, None if nvr_id == "all" else nvr_id)
                if not nvr:
                    self._send_json(404, {"ok": False, "error": "Регистратор не найден", "segments": []})
                    return
                hv = _get_cached_client(cfg, nvr)
                res = hv.list_archive_segments(ch, date_s, timeout=8)
                res["nvr_id"] = nvr["id"]
                res["nvr_name"] = nvr["name"]
                res["host"] = nvr.get("host", "")
                res["demo_mode"] = False
                self._send_json(200, res)
                return

            if path == "/api/archive/grid-summary":
                import datetime as dt
                from concurrent.futures import ThreadPoolExecutor

                cfg = load_config(cfg_path)
                sel_nvr = (qs.get("nvr", ["all"])[0]).strip() or "all"
                date_s = (qs.get("date", [dt.date.today().isoformat()])[0]).strip()
                force = (qs.get("refresh", ["0"])[0]).strip() in ("1", "true", "yes")

                if not is_nvr_configured(cfg):
                    self._send_json(200, _build_demo_archive_grid_summary(cfg, sel_nvr, date_s))
                    return

                nvrs = get_nvrs(cfg)
                if sel_nvr != "all":
                    t_nvr = get_nvr_by_id(cfg, sel_nvr)
                    targets = [t_nvr] if t_nvr else []
                else:
                    targets = [n for n in nvrs if str(n.get("host") or "").strip()]
                if not targets:
                    self._send_json(404, {"ok": False, "error": "Регистраторы не найдены", "per_key": {}, "combined_bars": []})
                    return

                now_m = time.monotonic()

                def _load_one_nvr(nvr: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                    ckey = f"{nvr['id']}:{date_s}"
                    if not force:
                        with _ARCH_GRID_CACHE_LOCK:
                            hit = _ARCH_GRID_CACHE.get(ckey)
                            if hit and (now_m - hit[0]) < _ARCH_GRID_TTL:
                                return nvr, hit[1]
                    hv = _get_cached_client(cfg, nvr)
                    res = hv.list_archive_grid_summary(None, date_s, timeout=6)
                    if res.get("ok"):
                        with _ARCH_GRID_CACHE_LOCK:
                            _ARCH_GRID_CACHE[ckey] = (now_m, res)
                    return nvr, res

                if len(targets) > 1:
                    with ThreadPoolExecutor(max_workers=min(4, len(targets))) as pool:
                        fetched = list(pool.map(_load_one_nvr, targets))
                else:
                    fetched = [_load_one_nvr(t) for t in targets]

                per_key: dict[str, dict[str, Any]] = {}
                shifts_by_nvr: dict[str, int] = {}
                all_segs: list[dict[str, Any]] = []
                any_ok = False
                for nvr, nres in fetched:
                    nid = nvr["id"]
                    if nres.get("ok"):
                        any_ok = True
                    shifts_by_nvr[nid] = int(nres.get("raw_shift_sec") or 0)
                    for ch_k, ch_data in (nres.get("per_channel") or {}).items():
                        enriched = {**ch_data, "nvr_id": nid, "nvr_name": nvr["name"], "host": nvr.get("host", "")}
                        per_key[f"{nid}:{ch_k}"] = enriched
                        all_segs.extend(ch_data.get("segments") or [])

                combined = HikvisionClient.merge_continuous_bars(
                    [{**s, "record_type": "timing"} for s in all_segs],
                    gap_tolerance_sec=20,
                )
                self._send_json(
                    200,
                    {
                        "ok": any_ok,
                        "demo_mode": False,
                        "date": date_s,
                        "per_key": per_key,
                        "shifts_by_nvr": shifts_by_nvr,
                        "combined_bars": combined,
                        "total_segments": len(all_segs),
                        "error": None if any_ok else "Не удалось получить записи архива с NVR",
                    },
                )
                return

            if path == "/api/archive/play-mux":
                import datetime as dt

                cfg = load_config(cfg_path)
                cams_param = (qs.get("cams", [""])[0]).strip()
                date_s = (qs.get("date", [dt.date.today().isoformat()])[0]).strip()
                try:
                    start_sec = max(0, min(86397, int(qs.get("start_sec", ["0"])[0])))
                except ValueError:
                    start_sec = 0
                try:
                    end_sec = max(start_sec + 2, min(86399, int(qs.get("end_sec", ["86399"])[0])))
                except ValueError:
                    end_sec = 86399
                try:
                    scale = float(qs.get("scale", ["1"])[0])
                except ValueError:
                    scale = 1.0
                # Optional per-NVR shift_sec map: "nvr1:18000,nvr2:0"
                shifts_map: dict[str, int] = {}
                for pair in (qs.get("shifts", [""])[0]).split(","):
                    if ":" in pair:
                        k, v = pair.rsplit(":", 1)
                        try:
                            shifts_map[k.strip()] = int(v.strip())
                        except ValueError:
                            pass

                raw_items = [x.strip() for x in cams_param.split(",") if x.strip()][:9]
                if not raw_items:
                    self._send_json(400, {"ok": False, "error": "Missing cams parameter"})
                    return

                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()

                if not is_nvr_configured(cfg):
                    try:
                        for idx in range(len(raw_items)):
                            self.wfile.write(pack_mux_packet(MSG_ERROR, idx, 0, 0, b"DEMO"))
                        self.wfile.flush()
                    except OSError:
                        pass
                    return

                # Atomically abort ALL previous archive playback sessions across the grid!
                sessions = GLOBAL_ARCHIVE_PLAYER.start_batch(len(raw_items))
                out_q: queue.Queue[tuple[int, int, int, int, bytes]] = queue.Queue(maxsize=1024)
                workers: list[threading.Thread] = []
                done_count = [0]
                done_lock = threading.Lock()
                n_total = len(raw_items)

                def _run_cam_worker(idx: int, item: str, sess: Any) -> None:
                    try:
                        if ":" in item:
                            nid, ch_s = item.rsplit(":", 1)
                        else:
                            nid, ch_s = "", item
                        if not ch_s.isdigit():
                            out_q.put((MSG_ERROR, idx, 0, 0, b"Invalid channel"))
                            return
                        nvr = get_nvr_by_id(cfg, nid or None)
                        if not nvr:
                            out_q.put((MSG_ERROR, idx, 0, 0, b"NVR not found"))
                            return
                        ch_num = int(ch_s)
                        shift_s = shifts_map.get(nvr["id"], 0)
                        pb_path = build_continuous_playback_path(ch_num, date_s, start_sec, end_sec, raw_shift_sec=shift_s)

                        def _enqueue(mtype: int, flags: int, ts_ms: int, payload: bytes) -> None:
                            if sess.stop_event.is_set():
                                raise BrokenPipeError("aborted")
                            try:
                                out_q.put_nowait((mtype, idx, flags, ts_ms, payload))
                            except queue.Full:
                                pass

                        sess.stream_to(
                            host=str(nvr.get("host") or "").strip(),
                            port=int(nvr.get("rtsp_port") or 554),
                            username=str(nvr.get("username") or "admin").strip(),
                            password=str(nvr.get("password") or ""),
                            playback_path=pb_path,
                            scale=scale,
                            write_pkt=_enqueue,
                        )
                    finally:
                        with done_lock:
                            done_count[0] += 1

                try:
                    self.wfile.write(pack_mux_packet(MSG_HEARTBEAT, 0, 0, 0, b""))
                    self.wfile.flush()
                    for idx, item in enumerate(raw_items):
                        t = threading.Thread(target=_run_cam_worker, args=(idx, item, sessions[idx]), daemon=True)
                        workers.append(t)
                        t.start()

                    while True:
                        try:
                            mtype, cidx, flags, ts_ms, payload = out_q.get(timeout=1.0)
                            self.wfile.write(pack_mux_packet(mtype, cidx, flags, ts_ms, payload))
                            self.wfile.flush()
                        except queue.Empty:
                            with done_lock:
                                finished = done_count[0] >= n_total
                            if finished and out_q.empty():
                                break
                            self.wfile.write(pack_mux_packet(MSG_HEARTBEAT, 0, 0, 0, b""))
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
                finally:
                    for s in sessions:
                        s.abort()
                    GLOBAL_ARCHIVE_PLAYER.release_batch(sessions)
                return

            if path == "/api/archive/play":
                cfg = load_config(cfg_path)
                nvr_id = (qs.get("nvr", [""])[0]).strip() or None
                pb_path = (qs.get("path", [""])[0]).strip()
                try:
                    scale = float(qs.get("scale", ["1"])[0])
                except ValueError:
                    scale = 1.0
                try:
                    offset_sec = max(0, int(qs.get("offset_sec", ["0"])[0]))
                except ValueError:
                    offset_sec = 0

                if not pb_path.startswith("/Streaming/tracks/"):
                    self._send_json(400, {"ok": False, "error": "Некорректный путь записи архива"})
                    return
                if not is_nvr_configured(cfg):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        self.wfile.write(pack_mux_packet(MSG_ERROR, 0, 0, 0, b"DEMO"))
                        self.wfile.flush()
                    except OSError:
                        pass
                    return
                nvr = get_nvr_by_id(cfg, None if nvr_id == "all" else nvr_id)
                if not nvr:
                    self._send_json(404, {"ok": False, "error": "Регистратор не найден"})
                    return

                shifted_path = shift_playback_path_starttime(pb_path, offset_sec) if offset_sec > 0 else pb_path
                # Immediately abort any previous archive RTSP session so clip switching NEVER hangs!
                sess = GLOBAL_ARCHIVE_PLAYER.start_new()
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("Connection", "close")
                self.end_headers()

                def _write_pkt(msg_type: int, flags: int, ts_ms: int, payload: bytes) -> None:
                    self.wfile.write(pack_mux_packet(msg_type, 0, flags, ts_ms, payload))
                    self.wfile.flush()

                try:
                    _write_pkt(MSG_HEARTBEAT, 0, 0, b"")
                    sess.stream_to(
                        host=str(nvr.get("host") or "").strip(),
                        port=int(nvr.get("rtsp_port") or 554),
                        username=str(nvr.get("username") or "admin").strip(),
                        password=str(nvr.get("password") or ""),
                        playback_path=shifted_path,
                        scale=scale,
                        write_pkt=_write_pkt,
                    )
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    sess.abort()
                finally:
                    GLOBAL_ARCHIVE_PLAYER.release(sess)
                return

            if path == "/api/archive/download":
                cfg = load_config(cfg_path)
                nvr_id = (qs.get("nvr", [""])[0]).strip() or None
                pb_path = (qs.get("path", [""])[0]).strip()
                fname_raw = (qs.get("name", ["archive_clip.mp4"])[0]).strip()
                safe_fname = "".join(c if (c.isalnum() or c in "._-") else "_" for c in fname_raw)[:80] or "archive_clip.mp4"
                if not safe_fname.lower().endswith(".mp4"):
                    safe_fname += ".mp4"
                if not pb_path.startswith("/Streaming/tracks/"):
                    self._send_json(400, {"ok": False, "error": "Некорректный путь записи архива"})
                    return
                if not is_nvr_configured(cfg):
                    self._send_json(400, {"ok": False, "error": "Скачивание доступно только при подключении реального NVR"})
                    return
                nvr = get_nvr_by_id(cfg, None if nvr_id == "all" else nvr_id)
                if not nvr:
                    self._send_json(404, {"ok": False, "error": "Регистратор не найден"})
                    return
                hv = _get_cached_client(cfg, nvr)
                st, raw_clip, err = hv.download_archive_clip(pb_path, timeout=45)
                if st != 200 or not raw_clip:
                    self._send_json(502, {"ok": False, "error": err or "Не удалось скачать видео с регистратора"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", "video/mp4")
                self.send_header("Content-Disposition", f'attachment; filename="{safe_fname}"')
                self.send_header("Content-Length", str(len(raw_clip)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw_clip)
                return

            if path == "/api/dates":
                sel_nvr = (qs.get("nvr", ["all"])[0]).strip() or "all"
                cfg = load_config(cfg_path)
                meta_root = resolve_meta_dir(cfg)
                snap_root = resolve_snapshots_dir(cfg)
                base = meta_root if is_nvr_configured(cfg) else (snap_root / "_demo")
                self._send_json(200, {"ok": True, "dates": list_archive_dates(base, nvr_id=sel_nvr)})
                return

            if path == "/api/run":
                date_s = (qs.get("date", [""])[0]).strip()
                slot_s = (qs.get("slot", ["morning"])[0]).strip()
                sel_nvr = (qs.get("nvr", ["all"])[0]).strip() or "all"
                cfg = load_config(cfg_path)
                meta_root = resolve_meta_dir(cfg)
                snap_root = resolve_snapshots_dir(cfg)
                base = meta_root if is_nvr_configured(cfg) else (snap_root / "_demo")
                rep = load_run(base, date_s, slot_s, nvr_id=sel_nvr)
                if not rep:
                    self._send_json(404, {"ok": False, "error": f"Слот {date_s}/{slot_s} не найден"})
                    return
                self._send_json(200, {"ok": True, "run": rep})
                return

            if path == "/api/config":
                cfg = load_config(cfg_path)
                self._send_json(200, {"ok": True, "version": "3.5", "config": mask_config(cfg)})
                return

            self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})

        def do_POST(self) -> None:
            path = urllib.parse.urlparse(self.path).path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                return

            cfg = load_config(cfg_path)

            if path == "/api/nvrs/probe":
                host = str(body.get("host") or "").strip()
                if not host:
                    self._send_json(400, {"ok": False, "error": "Укажите IP регистратора"})
                    return
                open_map = probe_nvr_ports(host)
                rec_https = False
                rec_port = 80
                if open_map.get(80):
                    rec_https, rec_port = False, 80
                elif open_map.get(443):
                    rec_https, rec_port = True, 443
                elif open_map.get(8080):
                    rec_https, rec_port = False, 8080
                elif open_map.get(8443):
                    rec_https, rec_port = True, 8443
                self._send_json(
                    200,
                    {
                        "ok": any(open_map.values()),
                        "host": host,
                        "ports": {str(k): v for k, v in open_map.items()},
                        "recommended": {"use_https": rec_https, "port": rec_port, "rtsp_port": 554},
                    },
                )
                return

            if path == "/api/nvrs":
                nvrs = get_nvrs(cfg)
                edit_id = str(body.get("id") or "").strip()
                existing_idx = next((i for i, x in enumerate(nvrs) if x["id"] == edit_id), None) if edit_id else None
                existing = nvrs[existing_idx] if existing_idx is not None else None

                new_item = dict(existing or {})
                for k in ("name", "host", "port", "rtsp_port", "service_port", "use_https", "username", "snapshot_stream", "channel_count_hint"):
                    if k in body and body[k] is not None:
                        new_item[k] = body[k]
                pw_in = body.get("password")
                if pw_in not in (None, "", "***"):
                    new_item["password"] = str(pw_in)
                elif existing:
                    new_item["password"] = existing.get("password", "")
                if not str(new_item.get("host") or "").strip():
                    self._send_json(400, {"ok": False, "error": "Укажите IP или хост регистратора"})
                    return

                other_ids = {x["id"] for i, x in enumerate(nvrs) if i != existing_idx}
                norm = normalize_nvr(new_item, index=(existing_idx + 1 if existing_idx is not None else len(nvrs) + 1), existing_ids=other_ids)
                if existing_idx is not None:
                    norm["id"] = existing["id"]
                    nvrs[existing_idx] = norm
                else:
                    nvrs.append(norm)

                cfg["nvrs"] = nvrs
                save_config(cfg, cfg_path)
                # Drop stale cached report for this NVR so the dashboard re-queries with new host/credentials immediately
                try:
                    mf = resolve_meta_dir(cfg) / "latest_multi.json"
                    if mf.exists():
                        mdata = json.loads(mf.read_text(encoding="utf-8"))
                        if isinstance(mdata, dict) and norm["id"] in mdata:
                            mdata.pop(norm["id"], None)
                            mf.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass

                test_res = None
                if body.get("test_connection", True):
                    hv = HikvisionClient(cfg_for_nvr(cfg, norm))
                    test_res = hv.get_device_info(timeout=6)
                    if (not test_res.get("ok")) and ("401" in str(test_res.get("error") or "")) and norm["username"] != norm["username"].lower():
                        norm["username"] = norm["username"].lower()
                        hv2 = HikvisionClient(cfg_for_nvr(cfg, norm))
                        t2 = hv2.get_device_info(timeout=6)
                        if t2.get("ok"):
                            hv = hv2
                            test_res = t2
                            save_config(cfg, cfg_path)
                    if test_res.get("ok"):
                        ch_r = hv.list_channels(timeout=5)
                        test_res["channels_count"] = len(ch_r.get("channels", []))
                    else:
                        ch_r = hv.list_channels(timeout=6)
                        if ch_r.get("ok") and ch_r.get("channels"):
                            test_res = {
                                "ok": True,
                                "device_name": f"{norm['name']} (viewer)",
                                "model": "Hikvision NVR",
                                "channels_count": len(ch_r.get("channels", [])),
                                "error": None,
                            }

                self._send_json(200, {"ok": True, "nvr_id": norm["id"], "config": mask_config(load_config(cfg_path)), "test": test_res})
                return

            if path == "/api/nvrs/delete":
                target_id = str(body.get("id") or "").strip()
                nvrs = [x for x in get_nvrs(cfg) if x["id"] != target_id]
                cfg["nvrs"] = nvrs
                save_config(cfg, cfg_path)
                try:
                    mf = resolve_meta_dir(cfg) / "latest_multi.json"
                    if mf.exists():
                        mdata = json.loads(mf.read_text(encoding="utf-8"))
                        if isinstance(mdata, dict) and target_id in mdata:
                            mdata.pop(target_id, None)
                            mf.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
                self._send_json(200, {"ok": True, "config": mask_config(load_config(cfg_path))})
                return

            if path == "/api/channel-override":
                nid = str(body.get("nvr_id") or "").strip()
                ch_s = str(int(body.get("channel") or 0))
                nvrs = get_nvrs(cfg)
                target = next((x for x in nvrs if x["id"] == nid), None) or (nvrs[0] if nvrs else None)
                if not target or ch_s == "0":
                    self._send_json(400, {"ok": False, "error": "Не указан регистратор или канал"})
                    return
                ov_map = dict(target.get("channel_overrides") or {})
                cur = dict(ov_map.get(ch_s) or {})
                snap_url = str(body.get("snapshot_url") or "").strip()
                rtsp_url = str(body.get("rtsp_url") or "").strip()
                cam_user = str(body.get("username") or "").strip()
                cam_pass = body.get("password")
                if snap_url or rtsp_url or cam_user or (cam_pass not in (None, "", "***")):
                    cur["snapshot_url"] = snap_url
                    cur["rtsp_url"] = rtsp_url
                    cur["username"] = cam_user
                    if cam_pass not in (None, "", "***"):
                        cur["password"] = str(cam_pass)
                    ov_map[ch_s] = cur
                else:
                    ov_map.pop(ch_s, None)
                target["channel_overrides"] = ov_map
                cfg["nvrs"] = nvrs
                save_config(cfg, cfg_path)
                try:
                    mf = resolve_meta_dir(cfg) / "latest_multi.json"
                    if mf.exists():
                        mdata = json.loads(mf.read_text(encoding="utf-8"))
                        if isinstance(mdata, dict) and target["id"] in mdata:
                            mdata.pop(target["id"], None)
                            mf.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
                self._send_json(200, {"ok": True, "nvr_id": target["id"], "channel": int(ch_s)})
                return

            if path == "/api/capture":
                ch = body.get("channel")
                nid = str(body.get("nvr_id") or "").strip()
                if nid == "all":
                    nid = ""
                slot = normalize_slot(body.get("slot"))
                ch_filter = [int(ch)] if ch else None
                res = run_capture(cfg, slot=slot, channels_filter=ch_filter, notify=ch_filter is None, nvr_id=nid or None)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/diagnose":
                host = str(body.get("host") or "").strip() or None
                nid = str(body.get("nvr_id") or "").strip() or None
                ch = int(body["channel"]) if body.get("channel") else None
                if not host and not is_nvr_configured(cfg):
                    self._send_json(400, {"ok": False, "error": "Регистратор не настроен. Нажмите «+ Добавить NVR»."})
                    return
                nvr = get_nvr_by_id(cfg, None if nid == "all" else nid)
                res = HikvisionClient(cfg_for_nvr(cfg, nvr) if nvr else cfg).diagnose_network(host=host, channel=ch)
                self._send_json(200, res)
                return

            if path == "/api/chat":
                msg = str(body.get("message") or "").strip()
                if not msg:
                    self._send_json(400, {"ok": False, "error": "Пустое сообщение"})
                    return
                history = body.get("history") if isinstance(body.get("history"), list) else []
                res = HikvisionAgent(cfg).chat(msg, history=history)
                self._send_json(200, res)
                return

            if path == "/api/config":
                # Update global settings (schedule, llm, storage) + optional legacy single-nvr
                if "nvr" in body and isinstance(body["nvr"], dict) and str(body["nvr"].get("host") or "").strip():
                    nvrs = get_nvrs(cfg)
                    inc = dict(body["nvr"])
                    old_pw = str(nvrs[0].get("password") or "") if nvrs else ""
                    if inc.get("password") in (None, "", "***"):
                        inc["password"] = old_pw
                    norm0 = normalize_nvr(inc, index=1)
                    if nvrs:
                        norm0["id"] = nvrs[0]["id"]
                        nvrs[0] = norm0
                    else:
                        nvrs = [norm0]
                    cfg["nvrs"] = nvrs

                if "schedule" in body and isinstance(body["schedule"], dict):
                    cfg["schedule"].update(body["schedule"])
                if "storage" in body and isinstance(body["storage"], dict):
                    cfg["storage"].update(body["storage"])
                if "llm" in body and isinstance(body["llm"], dict):
                    inc_llm = dict(body["llm"])
                    existing_ak = str(cfg.get("llm", {}).get("api_key") or "")
                    if inc_llm.get("api_key") in (None, "", "***") and not body.get("clear_api_key"):
                        inc_llm["api_key"] = existing_ak
                    inc_llm.pop("api_key_set", None)
                    cfg["llm"].update(inc_llm)

                save_config(cfg, cfg_path)
                updated = load_config(cfg_path)
                self._send_json(200, {"ok": True, "config": mask_config(updated)})
                return

            if path == "/api/schedule":
                action = str(body.get("action") or "status")
                if action == "install":
                    morning = str(body.get("morning") or cfg["schedule"]["morning"])
                    evening = str(body.get("evening") or cfg["schedule"]["evening"])
                    try:
                        res = install_tasks(morning, evening)
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    cfg["schedule"]["morning"] = morning
                    cfg["schedule"]["evening"] = evening
                    save_config(cfg, cfg_path)
                    res["tasks_status"] = get_tasks_status()
                    self._send_json(200, res)
                    return
                if action == "remove":
                    res = remove_tasks()
                    res["tasks_status"] = get_tasks_status()
                    self._send_json(200, res)
                    return
                self._send_json(200, {"ok": True, "tasks_status": get_tasks_status()})
                return

            if path == "/api/archive/stop":
                GLOBAL_ARCHIVE_PLAYER.stop_active()
                self._send_json(200, {"ok": True})
                return

            if path == "/api/test-toast":
                res = send_windows_toast("Hikvision Monitor", "Тестовое уведомление Windows работает корректно.")
                self._send_json(200, res)
                return

            if path == "/api/open-ie":
                nid = str(body.get("nvr_id") or "").strip() or None
                nvr = get_nvr_by_id(cfg, None if nid == "all" else nid)
                if not nvr or not str(nvr.get("host") or "").strip():
                    self._send_json(400, {"ok": False, "error": "Сначала добавьте регистратор в Настройках."})
                    return
                res = open_nvr_ie(cfg_for_nvr(cfg, nvr))
                self._send_json(200 if res.get("ok") else 400, res)
                return

            self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})

    return HikHandler


def create_server(host: str = "127.0.0.1", port: int = 8787, cfg_path: Path | None = None, web_dir: Path | None = None) -> ReusableThreadingHTTPServer:
    return ReusableThreadingHTTPServer((host, port), make_handler(cfg_path=cfg_path, web_dir=web_dir))
