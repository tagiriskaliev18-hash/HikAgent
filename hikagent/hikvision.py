"""Hikvision ISAPI (stdlib HTTP Digest/Basic Auth, zero dependencies), RTSP fallback & IE launcher."""

from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any


def _strip_ns(tag: str) -> str:
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _find_text(elem: ET.Element, *names: str, default: str = "") -> str:
    wanted = set(names)
    for node in elem.iter():
        if _strip_ns(node.tag) in wanted and node.text is not None:
            return node.text.strip()
    return default


def _iter_tag(root: ET.Element, name: str) -> list[ET.Element]:
    return [el for el in root.iter() if _strip_ns(el.tag) == name]


def redact_secrets(text: str, password: str) -> str:
    if not text:
        return text
    if password:
        text = text.replace(password, "***").replace(urllib.parse.quote(password, safe=""), "***")
    return text


def build_nvr_web_url(cfg: dict[str, Any]) -> str:
    nvr = cfg.get("nvr", {})
    host = str(nvr.get("host", "")).strip()
    if not host:
        raise ValueError("NVR host is not configured")
    scheme = "https" if nvr.get("use_https") else "http"
    port = int(nvr.get("port") or (443 if scheme == "https" else 80))
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        return f"{scheme}://{host}/"
    return f"{scheme}://{host}:{port}/"


def open_nvr_ie(cfg: dict[str, Any]) -> dict[str, Any]:
    """Launch classic Internet Explorer pointed at NVR web UI (for legacy Hikvision ActiveX)."""
    try:
        url = build_nvr_web_url(cfg)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return {"ok": False, "error": "Invalid NVR URL"}

    safe_url = url.replace("'", "").replace('"', "")
    ps_cmd = (
        "$ie = New-Object -ComObject InternetExplorer.Application; "
        f"$ie.Navigate('{safe_url}'); "
        "$ie.Visible = $true"
    )
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd])
        return {"ok": True, "url": url}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def probe_nvr_ports(host: str, ports: tuple[int, ...] = (80, 443, 8080, 8443, 554, 8000), timeout: float = 1.2) -> dict[int, bool]:
    """Quickly check which Hikvision ports are reachable on host."""
    res: dict[int, bool] = {}
    for port in ports:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            res[port] = s.connect_ex((host, port)) == 0
        except Exception:
            res[port] = False
        finally:
            s.close()
    return res


class HikvisionClient:
    """Zero-dependency client for Hikvision NVR/IPC ISAPI (Digest/Basic Auth) + RTSP fallback."""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        nvr = cfg.get("nvr", {})
        self.host = str(nvr.get("host", "")).strip()
        self.port = int(nvr.get("port") or 80)
        self.rtsp_port = int(nvr.get("rtsp_port") or 554)
        self.service_port = int(nvr.get("service_port") or 8000)
        self.use_https = bool(nvr.get("use_https", False))
        self.username = str(nvr.get("username", "admin")).strip()
        self.password = str(nvr.get("password") or "")
        self.snapshot_stream = str(nvr.get("snapshot_stream", "main")).lower()
        self.channel_count_hint = int(nvr.get("channel_count_hint") or 0)
        self.channel_overrides: dict[str, Any] = dict(nvr.get("channel_overrides") or {})
        self.ffmpeg_path_hint = str(cfg.get("storage", {}).get("ffmpeg_path") or "").strip()

        scheme = "https" if self.use_https else "http"
        self.base_url = f"{scheme}://{self.host}:{self.port}"
        self._opener = self._build_opener()

    def _find_ffmpeg(self) -> str | None:
        if self.ffmpeg_path_hint and Path(self.ffmpeg_path_hint).is_file():
            return self.ffmpeg_path_hint
        found = shutil.which("ffmpeg")
        if found:
            return found
        for cand in (
            r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
            r"C:\ffmpeg\bin\ffmpeg.exe",
            r"C:\Program Files\VideoLAN\VLC\ffmpeg.exe",
        ):
            if Path(cand).is_file():
                return cand
        return None

    def _fetch_direct_url_jpeg(
        self,
        url: str,
        username: str = "",
        password: str = "",
        timeout: int = 4,
    ) -> bytes | None:
        u = username or self.username
        p = password if password != "" else self.password
        parsed = urllib.parse.urlparse(url)
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        if parsed.hostname:
            base = f"{parsed.scheme}://{parsed.netloc}"
            mgr.add_password(None, base, u, p)
            mgr.add_password(None, parsed.netloc, u, p)
            mgr.add_password(None, parsed.hostname, u, p)
        handlers: list[Any] = [
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPDigestAuthHandler(mgr),
            urllib.request.HTTPBasicAuthHandler(mgr),
        ]
        if parsed.scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "HikAgent/2.0"})
        try:
            with opener.open(req, timeout=timeout) as resp:
                if int(resp.status) == 200:
                    data = resp.read()
                    if data.startswith(b"\xff\xd8"):
                        return data
        except Exception:
            return None
        return None

    def _try_custom_camera_snapshot(
        self,
        channel: int,
        camera_ip: str = "",
        timeout: int = 4,
    ) -> tuple[bytes | None, str | None]:
        """Try per-channel custom HTTP URL or common third-party IP camera snapshot paths (for Hikvision Custom 1)."""
        ov = self.channel_overrides.get(str(channel)) or {}
        ov_user = str(ov.get("username") or "").strip()
        ov_pass = str(ov.get("password") or "")
        custom_http = str(ov.get("snapshot_url") or "").strip()
        if custom_http:
            data = self._fetch_direct_url_jpeg(custom_http, ov_user, ov_pass, timeout=timeout)
            if data:
                return data, "custom_http"

        cam_ip = str(ov.get("ip") or camera_ip or "").strip()
        if cam_ip and cam_ip != self.host:
            for path in (
                "/cgi-bin/snapshot.cgi",
                "/cgi-bin/snapshot.cgi?channel=1",
                "/snap.jpg",
                "/onvif-http/snapshot?Profile_1",
                "/ISAPI/Streaming/channels/101/picture",
                "/images/snapshot.jpg",
            ):
                data = self._fetch_direct_url_jpeg(f"http://{cam_ip}{path}", ov_user, ov_pass, timeout=min(timeout, 3))
                if data:
                    return data, "direct_cam"
        return None, None

    def _build_opener(self) -> urllib.request.OpenerDirector:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        if self.host:
            mgr.add_password(None, self.base_url, self.username, self.password)
            mgr.add_password(None, f"{self.host}:{self.port}", self.username, self.password)
            mgr.add_password(None, self.host, self.username, self.password)
        handlers: list[Any] = [
            urllib.request.ProxyHandler({}),  # Direct LAN connection to NVR, never route NVR via corporate proxy
            urllib.request.HTTPDigestAuthHandler(mgr),
            urllib.request.HTTPBasicAuthHandler(mgr),
        ]
        if self.use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)

    def _get(self, path: str, timeout: int = 8) -> tuple[int, bytes]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(url, headers={"User-Agent": "HikAgent/1.0"})
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return int(resp.status), resp.read()
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            body = exc.read() if exc.fp else b""
            if code == 401:
                self._opener = self._build_opener()
            return code, body

    def stream_id_for_channel(self, channel: int) -> int:
        sub_offset = 2 if self.snapshot_stream == "sub" else 1
        return channel * 100 + sub_offset

    def rtsp_url(self, stream_id: int) -> str:
        user_q = urllib.parse.quote(self.username, safe="")
        pass_q = urllib.parse.quote(self.password, safe="")
        return f"rtsp://{user_q}:{pass_q}@{self.host}:{self.rtsp_port}/Streaming/Channels/{stream_id}"

    def parse_device_info_xml(self, xml_text: str) -> dict[str, Any]:
        root = ET.fromstring(xml_text)
        return {
            "ok": True,
            "device_name": _find_text(root, "deviceName"),
            "model": _find_text(root, "model"),
            "serial": _find_text(root, "serialNumber"),
            "firmware": _find_text(root, "firmwareVersion"),
            "mac": _find_text(root, "macAddress"),
            "error": None,
        }

    def get_device_info(self, timeout: int = 8) -> dict[str, Any]:
        if not self.host:
            return {"ok": False, "error": "NVR host не задан"}
        try:
            status, body = self._get("/ISAPI/System/deviceInfo", timeout=timeout)
            if status == 401:
                return {"ok": False, "error": "HTTP 401 Unauthorized (проверьте логин/пароль NVR)"}
            if status != 200:
                return {"ok": False, "error": f"HTTP {status} от /ISAPI/System/deviceInfo"}
            return self.parse_device_info_xml(body.decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"ok": False, "error": redact_secrets(str(exc), self.password)}

    def parse_input_proxy_channels_xml(self, xml_text: str) -> dict[int, dict[str, Any]]:
        root = ET.fromstring(xml_text)
        out: dict[int, dict[str, Any]] = {}
        for item in _iter_tag(root, "InputProxyChannel"):
            ch_raw = _find_text(item, "id")
            if not ch_raw.isdigit():
                continue
            ch = int(ch_raw)
            name = _find_text(item, "name") or f"Камера {ch:02d}"
            ip = _find_text(item, "ipAddress")
            out[ch] = {"channel": ch, "name": name, "ip": ip}
        return out

    def parse_input_proxy_status_xml(self, xml_text: str) -> list[dict[str, Any]]:
        root = ET.fromstring(xml_text)
        channels: list[dict[str, Any]] = []
        for item in _iter_tag(root, "InputProxyChannelStatus"):
            ch_raw = _find_text(item, "id")
            if not ch_raw.isdigit():
                continue
            ch = int(ch_raw)
            online_txt = _find_text(item, "online", default="false").lower()
            online = online_txt == "true"
            ip = _find_text(item, "ipAddress")
            err_desc = _find_text(item, "chanDetectResult") or _find_text(item, "status")
            channels.append(
                {
                    "channel": ch,
                    "stream_id": self.stream_id_for_channel(ch),
                    "name": f"Камера {ch:02d}",
                    "online": online,
                    "ip": ip,
                    "source": "input_proxy",
                    "raw_status": err_desc or ("online" if online else "offline"),
                }
            )
        return sorted(channels, key=lambda c: c["channel"])

    def parse_streaming_channels_xml(self, xml_text: str) -> list[dict[str, Any]]:
        root = ET.fromstring(xml_text)
        by_ch: dict[int, dict[str, Any]] = {}
        for item in _iter_tag(root, "StreamingChannel"):
            sid_raw = _find_text(item, "id")
            if not sid_raw.isdigit():
                continue
            sid = int(sid_raw)
            ch = sid // 100 if sid >= 100 else sid
            if ch <= 0:
                continue
            enabled = _find_text(item, "enabled", default="true").lower() == "true"
            name = _find_text(item, "channelName") or f"Камера {ch:02d}"
            wanted_sid = self.stream_id_for_channel(ch)
            if ch not in by_ch or sid == wanted_sid:
                by_ch[ch] = {
                    "channel": ch,
                    "stream_id": sid if sid in (ch * 100 + 1, ch * 100 + 2) else wanted_sid,
                    "name": name,
                    "online": enabled,
                    "ip": "",
                    "source": "streaming",
                    "raw_status": "enabled" if enabled else "disabled",
                }
        return [by_ch[k] for k in sorted(by_ch)]

    def list_channels(self, timeout: int = 8) -> dict[str, Any]:
        if not self.host:
            return {"ok": False, "channels": [], "error": "NVR host не задан"}

        names_by_ch: dict[int, dict[str, Any]] = {}
        try:
            st_m, body_m = self._get("/ISAPI/ContentMgmt/InputProxy/channels", timeout=timeout)
            if st_m == 200:
                names_by_ch = self.parse_input_proxy_channels_xml(body_m.decode("utf-8", errors="replace"))
        except Exception:
            pass

        try:
            st_s, body_s = self._get("/ISAPI/ContentMgmt/InputProxy/channels/status", timeout=timeout)
            if st_s == 200:
                chans = self.parse_input_proxy_status_xml(body_s.decode("utf-8", errors="replace"))
                for c in chans:
                    meta = names_by_ch.get(c["channel"])
                    if meta:
                        if meta.get("name"):
                            c["name"] = meta["name"]
                        if not c.get("ip") and meta.get("ip"):
                            c["ip"] = meta["ip"]
                if chans:
                    return {"ok": True, "channels": chans, "error": None}
        except Exception:
            pass

        try:
            st_r, body_r = self._get("/ISAPI/Streaming/channels", timeout=timeout)
            if st_r == 200:
                chans = self.parse_streaming_channels_xml(body_r.decode("utf-8", errors="replace"))
                if chans:
                    return {"ok": True, "channels": chans, "error": None}
            elif st_r == 401:
                return {"ok": False, "channels": [], "error": "HTTP 401 Unauthorized при опросе каналов"}
        except Exception as exc:
            err = redact_secrets(str(exc), self.password)
            if self.channel_count_hint > 0:
                fallback = [
                    {
                        "channel": ch,
                        "stream_id": self.stream_id_for_channel(ch),
                        "name": f"Камера {ch:02d}",
                        "online": True,
                        "ip": "",
                        "source": "hint",
                        "raw_status": f"fallback ({err})",
                    }
                    for ch in range(1, self.channel_count_hint + 1)
                ]
                return {"ok": True, "channels": fallback, "error": err}
            return {"ok": False, "channels": [], "error": err}

        if self.channel_count_hint > 0:
            fallback = [
                {
                    "channel": ch,
                    "stream_id": self.stream_id_for_channel(ch),
                    "name": f"Камера {ch:02d}",
                    "online": True,
                    "ip": "",
                    "source": "hint",
                    "raw_status": "channel_count_hint",
                }
                for ch in range(1, self.channel_count_hint + 1)
            ]
            return {"ok": True, "channels": fallback, "error": None}
        return {"ok": False, "channels": [], "error": "Каналы NVR не найдены"}

    def parse_hdd_xml(self, xml_text: str) -> list[dict[str, Any]]:
        root = ET.fromstring(xml_text)
        disks: list[dict[str, Any]] = []
        for hdd in _iter_tag(root, "hdd"):
            did = _find_text(hdd, "id")
            name = _find_text(hdd, "hddName") or f"HDD {did or len(disks) + 1}"
            status = _find_text(hdd, "status", default="unknown").lower()
            cap_s = _find_text(hdd, "capacity", default="0")
            free_s = _find_text(hdd, "freeSpace", default="0")
            cap = int(cap_s) if cap_s.isdigit() else 0
            free = int(free_s) if free_s.isdigit() else 0
            healthy = status in ("ok", "normal", "idle", "sleeping")
            disks.append(
                {
                    "id": did or str(len(disks) + 1),
                    "name": name,
                    "status": status,
                    "capacity_mb": cap,
                    "free_mb": free,
                    "healthy": healthy,
                }
            )
        return disks

    def get_hdd_status(self, timeout: int = 8) -> dict[str, Any]:
        if not self.host:
            return {"ok": False, "disks": [], "error": "NVR host не задан"}
        try:
            status, body = self._get("/ISAPI/ContentMgmt/Storage/hdd", timeout=timeout)
            if status != 200:
                return {"ok": False, "disks": [], "error": f"HTTP {status}"}
            disks = self.parse_hdd_xml(body.decode("utf-8", errors="replace"))
            return {"ok": True, "disks": disks, "error": None}
        except Exception as exc:
            return {"ok": False, "disks": [], "error": redact_secrets(str(exc), self.password)}

    def capture_snapshot(
        self,
        channel: int,
        stream_id: int | None,
        out_path: Path,
        timeout: int = 10,
        camera_ip: str = "",
    ) -> dict[str, Any]:
        sid = stream_id or self.stream_id_for_channel(channel)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        isapi_err = None
        ov = self.channel_overrides.get(str(channel)) or {}

        # If user explicitly configured a direct HTTP snapshot URL for this Custom channel, try it first
        if ov.get("snapshot_url"):
            direct_data, direct_method = self._try_custom_camera_snapshot(channel, camera_ip=camera_ip, timeout=min(timeout, 6))
            if direct_data:
                out_path.write_bytes(direct_data)
                return {"ok": True, "method": direct_method or "custom_http", "bytes": len(direct_data), "error": None}

        candidate_sids: list[int] = []
        for s in (sid, channel * 100 + 1, channel * 100 + 2, channel):
            if s > 0 and s not in candidate_sids:
                candidate_sids.append(s)

        for try_sid in candidate_sids:
            try:
                status, content = self._get(f"/ISAPI/Streaming/channels/{try_sid}/picture", timeout=timeout)
                if status == 200 and content.startswith(b"\xff\xd8"):
                    out_path.write_bytes(content)
                    return {"ok": True, "method": "isapi", "bytes": len(content), "error": None}
                isapi_err = f"ISAPI HTTP {status} (ch {try_sid})"
                if status == 401:
                    break
            except Exception as exc:
                isapi_err = redact_secrets(str(exc), self.password)
                break

        # On HTTP 403 (typical for Custom 1 / RTSP-only third-party cameras on Hikvision NVR), try direct camera HTTP snapshot
        if isapi_err and "403" in isapi_err:
            direct_data, direct_method = self._try_custom_camera_snapshot(channel, camera_ip=camera_ip, timeout=4)
            if direct_data:
                out_path.write_bytes(direct_data)
                return {"ok": True, "method": direct_method or "direct_cam", "bytes": len(direct_data), "error": None}

        ffmpeg = self._find_ffmpeg()
        if not ffmpeg:
            hint = (
                "Камера на протоколе Custom/RTSP (NVR вернул 403 на ISAPI-фото). Укажите прямой HTTP URL фото в настройках камеры или путь к ffmpeg.exe."
                if (isapi_err and "403" in isapi_err)
                else f"{isapi_err or 'ISAPI failed'}; ffmpeg не найден для RTSP-резерва"
            )
            return {"ok": False, "method": "isapi", "bytes": 0, "error": hint}

        rtsp = str(ov.get("rtsp_url") or "").strip() or self.rtsp_url(sid)
        cmd = [
            ffmpeg,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-rtsp_transport",
            "tcp",
            "-stimeout",
            "8000000",
            "-i",
            rtsp,
            "-frames:v",
            "1",
            "-q:v",
            "3",
            str(out_path),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=max(timeout + 6, 16))
            if proc.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
                return {"ok": True, "method": "rtsp", "bytes": out_path.stat().st_size, "error": None}
            rtsp_err = redact_secrets((proc.stderr or proc.stdout or f"ffmpeg exit {proc.returncode}").strip(), self.password)
            return {
                "ok": False,
                "method": "rtsp",
                "bytes": 0,
                "error": f"ISAPI: {isapi_err}; RTSP: {rtsp_err}",
            }
        except Exception as exc:
            return {
                "ok": False,
                "method": "rtsp",
                "bytes": 0,
                "error": f"ISAPI: {isapi_err}; RTSP: {redact_secrets(str(exc), self.password)}",
            }

    def fetch_live_jpeg(self, channel: int, stream: str = "sub", timeout: int = 5, camera_ip: str = "") -> tuple[bytes | None, str | None]:
        """Fetch a single live JPEG frame directly into memory (ISAPI + Custom 1 direct HTTP fallback)."""
        if not self.host:
            return None, "NVR host не задан"
        ov = self.channel_overrides.get(str(channel)) or {}
        if ov.get("snapshot_url"):
            data, _ = self._try_custom_camera_snapshot(channel, camera_ip=camera_ip, timeout=timeout)
            if data:
                return data, None

        primary = channel * 100 + (2 if stream == "sub" else 1)
        secondary = channel * 100 + (1 if stream == "sub" else 2)
        candidates: list[int] = []
        for s in (primary, secondary, channel):
            if s > 0 and s not in candidates:
                candidates.append(s)

        last_err = "ISAPI unavailable"
        for sid in candidates:
            try:
                status, content = self._get(f"/ISAPI/Streaming/channels/{sid}/picture", timeout=timeout)
                if status == 200 and content.startswith(b"\xff\xd8"):
                    return content, None
                last_err = f"HTTP {status} (ch {sid})"
                if status == 401:
                    break
            except Exception as exc:
                last_err = redact_secrets(str(exc), self.password)
                break
        if "403" in last_err and camera_ip:
            data, _ = self._try_custom_camera_snapshot(channel, camera_ip=camera_ip, timeout=3)
            if data:
                return data, None
        return None, last_err

    def iter_mjpeg_frames(self, channel: int, stream: str = "sub", target_fps: float = 5.0, camera_ip: str = ""):
        """Yield live JPEG frames via RTSP->MJPEG (if ffmpeg installed) or rapid ISAPI/direct JPEG polling."""
        sid = channel * 100 + (2 if stream == "sub" else 1)
        ov = self.channel_overrides.get(str(channel)) or {}
        ffmpeg = self._find_ffmpeg()
        if ffmpeg and self.host:
            rtsp = str(ov.get("rtsp_url") or "").strip() or self.rtsp_url(sid)
            fps_int = max(2, min(int(round(target_fps)), 15))
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-rtsp_transport",
                "tcp",
                "-stimeout",
                "6000000",
                "-i",
                rtsp,
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "6",
                "-r",
                str(fps_int),
                "pipe:1",
            ]
            proc = None
            try:
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
                buf = bytearray()
                got_any = False
                assert proc.stdout is not None
                while True:
                    chunk = proc.stdout.read(16384)
                    if not chunk:
                        break
                    buf.extend(chunk)
                    while True:
                        soi = buf.find(b"\xff\xd8")
                        if soi < 0:
                            buf.clear()
                            break
                        if soi > 0:
                            del buf[:soi]
                        eoi = buf.find(b"\xff\xd9", 2)
                        if eoi < 0:
                            break
                        frame = bytes(buf[: eoi + 2])
                        del buf[: eoi + 2]
                        got_any = True
                        yield frame
                if got_any:
                    return
            except GeneratorExit:
                return
            except Exception:
                pass
            finally:
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=2)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass

        # Universal zero-dependency ISAPI JPEG loop (works everywhere without ffmpeg)
        interval = 1.0 / max(0.5, min(target_fps, 8.0))
        consecutive_errors = 0
        while consecutive_errors < 5:
            t0 = time.perf_counter()
            frame, _ = self.fetch_live_jpeg(channel, stream=stream, timeout=5, camera_ip=camera_ip)
            if frame:
                consecutive_errors = 0
                yield frame
            else:
                consecutive_errors += 1
                time.sleep(0.4)
                continue
            elapsed = time.perf_counter() - t0
            wait = interval - elapsed
            if wait > 0:
                time.sleep(wait)

    def diagnose_network(self, host: str | None = None, channel: int | None = None) -> dict[str, Any]:
        target_host = (host or self.host or "").strip()
        if not target_host:
            return {"ok": False, "error": "IP/хост NVR или камеры не задан"}

        ping_ok = False
        ping_output = ""
        try:
            p = subprocess.run(
                ["ping", "-n", "2", "-w", "1200", target_host],
                capture_output=True,
                text=True,
                timeout=8,
            )
            ping_ok = p.returncode == 0
            ping_output = (p.stdout or p.stderr or "").strip()
        except Exception as exc:
            ping_output = str(exc)

        ports_to_check = sorted({self.port, 80, 443, self.rtsp_port, self.service_port})
        port_results: dict[str, dict[str, Any]] = {}
        for port in ports_to_check:
            t0 = time.perf_counter()
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.8)
            try:
                rc = s.connect_ex((target_host, port))
                ms = round((time.perf_counter() - t0) * 1000, 1)
                port_results[str(port)] = {"open": rc == 0, "latency_ms": ms}
            except Exception as exc:
                port_results[str(port)] = {"open": False, "error": str(exc)}
            finally:
                s.close()

        isapi_check = None
        if target_host == self.host:
            isapi_check = self.get_device_info(timeout=5)

        rtsp_probe = None
        if channel and int(channel) > 0 and target_host == self.host:
            with tempfile.TemporaryDirectory() as td:
                tmp_jpg = Path(td) / "probe.jpg"
                rtsp_probe = self.capture_snapshot(int(channel), None, tmp_jpg, timeout=8)

        return {
            "ok": ping_ok or any(v.get("open") for v in port_results.values()),
            "host": target_host,
            "ping_ok": ping_ok,
            "ping_summary": ping_output.splitlines()[-2:] if ping_output else [],
            "ports": port_results,
            "isapi_device_info": isapi_check,
            "rtsp_or_snapshot_probe": rtsp_probe,
        }
