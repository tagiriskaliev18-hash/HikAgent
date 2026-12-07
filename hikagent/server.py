"""Local-only HTTP dashboard & REST API server (bound strictly to 127.0.0.1)."""

from __future__ import annotations

import json
import mimetypes
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .agent import HikvisionAgent, list_ollama_models
from .capture import list_archive_dates, load_run, run_capture, save_live_frame_photo
from .config import (
    BASE_DIR,
    is_nvr_configured,
    load_config,
    mask_config,
    resolve_snapshots_dir,
    save_config,
)
from .demo import ensure_demo_archive
from .hikvision import HikvisionClient, open_nvr_ie
from .notifier import send_windows_toast
from .scheduler import get_tasks_status, install_tasks, remove_tasks

WEB_DIR = BASE_DIR / "web"

_EXTRA_MIMES = {
    ".woff2": "font/woff2",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _build_state_payload(cfg_path: Path | None = None) -> dict[str, Any]:
    cfg = load_config(cfg_path)
    snap_dir = resolve_snapshots_dir(cfg)
    configured = is_nvr_configured(cfg)

    if configured:
        latest_file = snap_dir / "latest_status.json"
        if latest_file.exists():
            try:
                run_data = json.loads(latest_file.read_text(encoding="utf-8"))
            except Exception:
                run_data = None
        else:
            run_data = None
        if not run_data:
            hv = HikvisionClient(cfg)
            dev = hv.get_device_info(timeout=5)
            ch_res = hv.list_channels(timeout=5)
            hdd_res = hv.get_hdd_status(timeout=5)
            cams = [
                {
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
            run_data = {
                "ok": bool(dev.get("ok") or ch_res.get("ok")),
                "demo_mode": False,
                "date": "",
                "slot": "",
                "timestamp": "",
                "host": cfg.get("nvr", {}).get("host", ""),
                "error": dev.get("error") or ch_res.get("error"),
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
        dates = list_archive_dates(snap_dir)
    else:
        run_data = ensure_demo_archive(snap_dir)
        dates = list_archive_dates(snap_dir / "_demo")

    ollama_info = list_ollama_models(cfg.get("llm", {}).get("ollama_url", "http://127.0.0.1:11434"))
    return {
        "ok": True,
        "configured": configured,
        "demo_mode": not configured,
        "run": run_data,
        "dates": dates,
        "schedule": {
            "config": cfg.get("schedule", {}),
            "tasks": get_tasks_status(),
        },
        "llm": {
            "model": cfg.get("llm", {}).get("model", "huihui_ai/qwen3-abliterated:8b"),
            "online": ollama_info["online"],
            "available_models": ollama_info["models"],
        },
    }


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
            self.send_header("Cache-Control", "no-store" if content_type.startswith("application/json") else "public, max-age=3600")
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

        def _stream_live_mjpeg(self, channel: int, stream: str, fps: float, save_photo: bool = False) -> None:
            cfg = load_config(cfg_path)
            if not is_nvr_configured(cfg):
                snap_root = resolve_snapshots_dir(cfg)
                rep = ensure_demo_archive(snap_root)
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
                        header = (
                            f"--frame\r\nContent-Type: {ctype}\r\nContent-Length: {len(raw)}\r\n\r\n"
                        ).encode("ascii")
                        self.wfile.write(header + raw + b"\r\n")
                        self.wfile.flush()
                        time.sleep(0.4)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    return
                return

            hv = HikvisionClient(cfg)
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
            self.send_header("Pragma", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()

            gen = hv.iter_mjpeg_frames(channel, stream=stream, target_fps=fps)
            saved_once = False
            try:
                for frame in gen:
                    if save_photo and not saved_once:
                        try:
                            save_live_frame_photo(cfg, channel, frame)
                        except Exception:
                            pass
                        saved_once = True
                    header = (
                        f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(frame)}\r\n\r\n"
                    ).encode("ascii")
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
                ch_s = path[len("/api/live-frame/"):].strip("/")
                if not ch_s.isdigit():
                    self._send_json(400, {"ok": False, "error": "Invalid channel"})
                    return
                ch = int(ch_s)
                stream = (qs.get("stream", ["sub"])[0]).strip().lower()
                if stream not in ("sub", "main"):
                    stream = "sub"
                save_flag = (qs.get("save", ["0"])[0]).strip() in ("1", "true", "yes")
                cfg = load_config(cfg_path)
                if not is_nvr_configured(cfg):
                    snap_root = resolve_snapshots_dir(cfg)
                    rep = ensure_demo_archive(snap_root)
                    cam = next((c for c in rep.get("cameras", []) if int(c["channel"]) == ch), None)
                    if not cam or not cam.get("image_path"):
                        self._send_json(404, {"ok": False, "error": "Demo camera not found"})
                        return
                    p = Path(cam["image_path"])
                    ctype = "image/svg+xml" if p.suffix.lower() == ".svg" else "image/jpeg"
                    self._send_bytes(200, p.read_bytes(), ctype)
                    return
                frame, err = HikvisionClient(cfg).fetch_live_jpeg(ch, stream=stream, timeout=6)
                if not frame:
                    self._send_json(502, {"ok": False, "error": err or "Live frame unavailable"})
                    return
                if save_flag:
                    try:
                        save_live_frame_photo(cfg, ch, frame)
                    except Exception:
                        pass
                self._send_bytes(200, frame, "image/jpeg")
                return

            if path.startswith("/api/live/"):
                ch_s = path[len("/api/live/"):].strip("/")
                if not ch_s.isdigit():
                    self._send_json(400, {"ok": False, "error": "Invalid channel"})
                    return
                ch = int(ch_s)
                stream = (qs.get("stream", ["sub"])[0]).strip().lower()
                if stream not in ("sub", "main"):
                    stream = "sub"
                save_photo = (qs.get("save_photo", ["1"])[0]).strip() in ("1", "true", "yes")
                try:
                    fps = float(qs.get("fps", ["6"])[0])
                except ValueError:
                    fps = 6.0
                self._stream_live_mjpeg(ch, stream=stream, fps=max(1.0, min(fps, 15.0)), save_photo=save_photo)
                return

            if path == "/api/state":
                self._send_json(200, _build_state_payload(cfg_path))
                return
            if path == "/api/dates":
                cfg = load_config(cfg_path)
                snap_root = resolve_snapshots_dir(cfg)
                base = snap_root if is_nvr_configured(cfg) else (snap_root / "_demo")
                self._send_json(200, {"ok": True, "dates": list_archive_dates(base)})
                return
            if path == "/api/run":
                date_s = (qs.get("date", [""])[0]).strip()
                slot_s = (qs.get("slot", ["morning"])[0]).strip()
                cfg = load_config(cfg_path)
                snap_root = resolve_snapshots_dir(cfg)
                base = snap_root if is_nvr_configured(cfg) else (snap_root / "_demo")
                rep = load_run(base, date_s, slot_s)
                if not rep:
                    self._send_json(404, {"ok": False, "error": f"Слот {date_s}/{slot_s} не найден"})
                    return
                self._send_json(200, {"ok": True, "run": rep})
                return
            if path == "/api/config":
                cfg = load_config(cfg_path)
                self._send_json(200, {"ok": True, "config": mask_config(cfg)})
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

            if path == "/api/capture":
                ch = body.get("channel")
                slot = str(body.get("slot") or "manual")
                if slot not in ("morning", "evening", "manual"):
                    slot = "manual"
                ch_filter = [int(ch)] if ch else None
                res = run_capture(cfg, slot=slot, channels_filter=ch_filter, notify=ch_filter is None)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            if path == "/api/diagnose":
                host = str(body.get("host") or "").strip() or None
                ch = int(body["channel"]) if body.get("channel") else None
                if not host and not is_nvr_configured(cfg):
                    self._send_json(400, {"ok": False, "error": "NVR не настроен. Укажите IP и пароль в Настройках."})
                    return
                res = HikvisionClient(cfg).diagnose_network(host=host, channel=ch)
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
                incoming_nvr = body.get("nvr") or {}
                existing_pw = str(cfg.get("nvr", {}).get("password") or "")
                new_pw = incoming_nvr.get("password")
                if new_pw in (None, "", "***") and not body.get("clear_password"):
                    incoming_nvr["password"] = existing_pw
                body["nvr"] = incoming_nvr
                test_conn = bool(body.pop("test_connection", False))
                body.pop("clear_password", None)
                if "nvr" in body and isinstance(body["nvr"], dict):
                    body["nvr"].pop("password_set", None)

                save_config(body, cfg_path)
                updated = load_config(cfg_path)
                test_res = None
                if test_conn and is_nvr_configured(updated):
                    test_res = HikvisionClient(updated).get_device_info(timeout=6)
                self._send_json(200, {"ok": True, "config": mask_config(updated), "test": test_res})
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

            if path == "/api/test-toast":
                res = send_windows_toast("Hikvision Monitor", "Тестовое уведомление Windows работает корректно.")
                self._send_json(200, res)
                return

            if path == "/api/open-ie":
                if not is_nvr_configured(cfg):
                    self._send_json(400, {"ok": False, "error": "Сначала укажите IP и учётные данные NVR в Настройках."})
                    return
                res = open_nvr_ie(cfg)
                self._send_json(200 if res.get("ok") else 400, res)
                return

            self._send_json(404, {"ok": False, "error": f"Unknown endpoint: {path}"})

    return HikHandler


def create_server(host: str = "127.0.0.1", port: int = 8787, cfg_path: Path | None = None, web_dir: Path | None = None) -> ReusableThreadingHTTPServer:
    return ReusableThreadingHTTPServer((host, port), make_handler(cfg_path=cfg_path, web_dir=web_dir))
