"""Hikvision ISAPI (stdlib HTTP Digest/Basic Auth, zero dependencies), RTSP fallback & IE launcher."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape as _xml_escape
from pathlib import Path
from typing import Any

_AUTH_PARAM_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')


def _parse_digest_challenge(header: str) -> dict[str, str]:
    params: dict[str, str] = {}
    for m in _AUTH_PARAM_RE.finditer(header or ""):
        params[m.group(1).lower()] = m.group(2) if m.group(2) is not None else (m.group(3) or "")
    return params


def _build_digest_auth_header(
    challenge: str,
    method: str,
    uri: str,
    username: str,
    password: str,
    nc: int = 1,
) -> str | None:
    """RFC 2617 / RFC 7616 HTTP Digest Auth (MD5, MD5-sess, SHA-256, SHA-256-sess)."""
    p = _parse_digest_challenge(challenge)
    realm = p.get("realm")
    nonce = p.get("nonce")
    if realm is None or not nonce:
        return None
    alg_raw = (p.get("algorithm") or "MD5").strip()
    alg = alg_raw.upper()
    if alg in ("SHA-256", "SHA-256-SESS", "SHA256"):
        hfn = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()
    elif alg in ("SHA-512-256", "SHA-512-256-SESS"):
        def hfn(s: str) -> str:
            try:
                return hashlib.new("sha512_256", s.encode("utf-8")).hexdigest()
            except ValueError:
                return hashlib.sha512(s.encode("utf-8")).hexdigest()
    else:
        hfn = lambda s: hashlib.md5(s.encode("utf-8")).hexdigest()

    cnonce = os.urandom(8).hex()
    nc_val = f"{nc:08x}"
    ha1 = hfn(f"{username}:{realm}:{password}")
    if alg.endswith("-SESS"):
        ha1 = hfn(f"{ha1}:{nonce}:{cnonce}")
    ha2 = hfn(f"{method.upper()}:{uri}")

    qop_list = [q.strip() for q in (p.get("qop") or "").split(",") if q.strip()]
    qop = "auth" if "auth" in qop_list else (qop_list[0] if qop_list else "")
    if qop:
        resp = hfn(f"{ha1}:{nonce}:{nc_val}:{cnonce}:{qop}:{ha2}")
    else:
        resp = hfn(f"{ha1}:{nonce}:{ha2}")

    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{resp}"',
    ]
    if p.get("algorithm"):
        parts.append(f"algorithm={alg_raw}")
    if p.get("opaque"):
        parts.append(f'opaque="{p["opaque"]}"')
    if qop:
        parts.append(f"qop={qop}")
        parts.append(f"nc={nc_val}")
        parts.append(f'cnonce="{cnonce}"')
    return "Digest " + ", ".join(parts)


def _encode_hik_session_password(
    username: str,
    password: str,
    challenge: str,
    iterations: int,
    is_irreversible: bool,
    salt: str,
) -> str:
    """Compute Hikvision ISAPI /ISAPI/Security/sessionLogin SHA-256 challenge hash."""
    def _s256(val: str) -> str:
        return hashlib.sha256(val.encode("utf-8")).hexdigest()

    iters = max(1, int(iterations or 100))
    if is_irreversible and salt:
        h = _s256(f"{username}{salt}{password}")
        h = _s256(f"{h}{challenge}")
        for _ in range(2, iters):
            h = _s256(h)
        return h
    h = f"{_s256(password)}{challenge}"
    for _ in range(1, iters):
        h = _s256(h)
    return h


def _extract_hik_xml_error(body: bytes) -> str:
    if not body:
        return ""
    try:
        txt = body.decode("utf-8", errors="replace").strip()
        if "<" not in txt:
            return ""
        root = ET.fromstring(txt)
        sub = _find_text(root, "subStatusCode")
        st = _find_text(root, "statusString")
        if sub and st:
            return f"{st}/{sub}"
        return sub or st
    except Exception:
        return ""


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
        self._auth_lock = threading.Lock()
        self._local = threading.local()
        self._working_stream_ids: dict[tuple[int, str], int] = {}
        self._direct_clients: dict[tuple[Any, ...], HikvisionClient] = {}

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
        uri = parsed.path or "/"
        if parsed.query:
            uri = f"{uri}?{parsed.query}"

        # For direct Hikvision / HiWatch ISAPI cameras, reuse full HikvisionClient (Keep-Alive + Digest + WebSession cookie)
        if parsed.hostname and "/isapi/" in uri.lower():
            use_https = parsed.scheme.lower() == "https"
            port = int(parsed.port or (443 if use_https else 80))
            dkey = (use_https, parsed.hostname, port, u, p)
            with self._auth_lock:
                sub = self._direct_clients.get(dkey)
                if sub is None:
                    sub = HikvisionClient(
                        {
                            "nvr": {
                                "host": parsed.hostname,
                                "port": port,
                                "use_https": use_https,
                                "username": u,
                                "password": p,
                            }
                        }
                    )
                    self._direct_clients[dkey] = sub
            try:
                st, data = sub._get(uri, timeout=timeout)
                if st == 200 and data.startswith(b"\xff\xd8"):
                    return data
            except Exception:
                return None
            return None

        handlers: list[Any] = [urllib.request.ProxyHandler({})]
        if parsed.scheme == "https":
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)
        base_headers = {"User-Agent": "HikAgent/2.1"}

        def _try_req(hdrs: dict[str, str]) -> tuple[int, bytes, list[str]]:
            req = urllib.request.Request(url, headers=hdrs)
            try:
                with opener.open(req, timeout=timeout) as resp:
                    return int(resp.status), resp.read(), list(resp.headers.get_all("WWW-Authenticate") or [])
            except urllib.error.HTTPError as exc:
                return int(exc.code), b"", list(exc.headers.get_all("WWW-Authenticate") or []) if exc.headers else []

        try:
            st, data, auths = _try_req(base_headers)
            if st == 200 and data.startswith(b"\xff\xd8"):
                return data
            if st == 401 and u:
                split_ch: list[str] = []
                for h in auths:
                    for part in re.split(r",\s*(?=(?:Digest|Basic)\s)", (h or "").strip(), flags=re.IGNORECASE):
                        if part.strip():
                            split_ch.append(part.strip())
                for ch in [c for c in split_ch if c.lower().startswith("digest ")]:
                    auth_h = _build_digest_auth_header(ch, "GET", uri, u, p, nc=1)
                    if not auth_h:
                        continue
                    st2, data2, _ = _try_req({**base_headers, "Authorization": auth_h})
                    if st2 == 200 and data2.startswith(b"\xff\xd8"):
                        return data2
                tok = base64.b64encode(f"{u}:{p}".encode("utf-8")).decode("ascii")
                st3, data3, _ = _try_req({**base_headers, "Authorization": f"Basic {tok}"})
                if st3 == 200 and data3.startswith(b"\xff\xd8"):
                    return data3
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
                "/ISAPI/Streaming/channels/102/picture",
                "/ISAPI/Streaming/channels/101/picture",
                "/cgi-bin/snapshot.cgi",
                "/cgi-bin/snapshot.cgi?channel=1",
                "/snap.jpg",
                "/onvif-http/snapshot?Profile_1",
                "/images/snapshot.jpg",
            ):
                data = self._fetch_direct_url_jpeg(f"http://{cam_ip}{path}", ov_user, ov_pass, timeout=min(timeout, 3))
                if data:
                    return data, "direct_cam"
        return None, None

    def _build_opener(self) -> urllib.request.OpenerDirector:
        handlers: list[Any] = [
            urllib.request.ProxyHandler({}),  # Direct LAN connection to NVR, never route NVR via corporate proxy
        ]
        if self.use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        return urllib.request.build_opener(*handlers)

    def _get_thread_conn(self, timeout: int = 8) -> http.client.HTTPConnection:
        conn = getattr(self._local, "conn", None)
        if conn is not None and conn.sock is not None:
            try:
                conn.sock.settimeout(timeout)
                return conn
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
        if self.use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            conn = http.client.HTTPSConnection(self.host, self.port, timeout=timeout, context=ctx)
        else:
            conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        self._local.conn = conn
        return conn

    def _reset_thread_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        self._local.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _raw_open(
        self,
        url: str,
        headers: dict[str, str],
        timeout: int = 8,
        method: str = "GET",
        req_body: bytes | None = None,
    ) -> tuple[int, bytes, list[str]]:
        """Direct LAN HTTP/1.1 Keep-Alive request (reuses per-thread socket, zero corporate proxy)."""
        parsed = urllib.parse.urlparse(url)
        req_path = parsed.path or "/"
        if parsed.query:
            req_path = f"{req_path}?{parsed.query}"
        req_headers = {"Connection": "keep-alive", **headers}
        if req_body is not None:
            req_headers.setdefault("Content-Length", str(len(req_body)))

        for attempt in range(2):
            conn = self._get_thread_conn(timeout=timeout)
            try:
                conn.request(method, req_path, body=req_body, headers=req_headers)
                resp = conn.getresponse()
                status = int(resp.status)
                body = resp.read()
                auths = list(resp.headers.get_all("WWW-Authenticate") or [])
                if resp.will_close:
                    self._reset_thread_conn()
                return status, body, auths
            except (http.client.HTTPException, OSError):
                self._reset_thread_conn()
                if attempt == 1:
                    raise
        return 500, b"", []

    def _session_headers(self, base_headers: dict[str, str]) -> dict[str, str]:
        hdrs = dict(base_headers)
        cookie = str(getattr(self, "_session_cookie", "") or "")
        tag = str(getattr(self, "_session_tag", "") or "")
        if cookie:
            hdrs["Cookie"] = cookie
        if tag:
            hdrs["SessionTag"] = tag
        return hdrs

    def _try_session_login(self, timeout: int = 6) -> bool:
        """Hikvision V4/V5 Web Session Login (/ISAPI/Security/sessionLogin -> WebSession cookie)."""
        if not self.username or getattr(self, "_session_login_failed", False):
            return False
        base_headers = {"User-Agent": "HikAgent/2.2"}
        rand8 = str(int(time.time() * 1000) % 100000000)
        q_user = urllib.parse.quote(self.username, safe="")
        cap_url = f"{self.base_url}/ISAPI/Security/sessionLogin/capabilities?username={q_user}&random={rand8}"
        try:
            st, cap_body, _ = self._raw_open(cap_url, base_headers, timeout=timeout)
            if st != 200 or not cap_body:
                self._session_login_failed = True
                return False
            root = ET.fromstring(cap_body.decode("utf-8", errors="replace"))
            session_id = _find_text(root, "sessionID")
            challenge = _find_text(root, "challenge")
            if not session_id or not challenge:
                self._session_login_failed = True
                return False
            iterations = int(_find_text(root, "iterations", default="100") or 100)
            is_irr = _find_text(root, "isIrreversible", default="false").lower() == "true"
            salt = _find_text(root, "salt", default="")
            ver = _find_text(root, "sessionIDVersion", default="2") or "2"

            enc_pw = _encode_hik_session_password(self.username, self.password, challenge, iterations, is_irr, salt)
            login_xml = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                "<SessionLogin>"
                f"<userName>{_xml_escape(self.username)}</userName>"
                f"<password>{enc_pw}</password>"
                f"<sessionID>{_xml_escape(session_id)}</sessionID>"
                "<isSessionIDValidLongTerm>false</isSessionIDValidLongTerm>"
                f"<sessionIDVersion>{_xml_escape(ver)}</sessionIDVersion>"
                "</SessionLogin>"
            ).encode("utf-8")
            login_url = f"{self.base_url}/ISAPI/Security/sessionLogin?timeStamp={int(time.time() * 1000)}"
            req = urllib.request.Request(
                login_url,
                data=login_xml,
                headers={**base_headers, "Content-Type": "application/xml; charset=UTF-8"},
                method="POST",
            )
            with self._opener.open(req, timeout=timeout) as resp:
                resp_body = resp.read()
                set_cookies = list(resp.headers.get_all("Set-Cookie") or [])
                pairs = [c.split(";", 1)[0].strip() for c in set_cookies if "=" in c]
                cookie_str = "; ".join(pairs)
                tag = ""
                try:
                    lroot = ET.fromstring(resp_body.decode("utf-8", errors="replace"))
                    tag = _find_text(lroot, "sessionTag", default="")
                except Exception:
                    pass
                if int(resp.status) == 200 and (cookie_str or tag):
                    self._session_cookie = cookie_str
                    self._session_tag = tag
                    return True
        except Exception:
            pass
        self._session_login_failed = True
        return False

    def _request(
        self,
        method: str,
        path: str,
        timeout: int = 8,
        req_body: bytes | None = None,
        content_type: str | None = None,
    ) -> tuple[int, bytes]:
        """ISAPI HTTP request with WebSession Cookie, RFC 7616 SHA-256/MD5 Digest Auth & Basic Auth fallback."""
        url = f"{self.base_url}{path}"
        base_headers = {"User-Agent": "HikAgent/3.2"}
        if content_type:
            base_headers["Content-Type"] = content_type

        # 1. Reuse active Hikvision WebSession cookie if already negotiated
        if getattr(self, "_session_cookie", "") or getattr(self, "_session_tag", ""):
            st, body, auths = self._raw_open(
                url, self._session_headers(base_headers), timeout=timeout, method=method, req_body=req_body
            )
            if st != 401:
                return st, body
            self._session_cookie = ""
            self._session_tag = ""
            self._session_login_failed = False

        # 2. Reuse last negotiated Digest challenge if available to save a round-trip
        with self._auth_lock:
            cached_ch = getattr(self, "_last_digest_challenge", "")
            nc = int(getattr(self, "_digest_nc", 0)) + 1 if cached_ch else 0
            if cached_ch:
                self._digest_nc = nc
        if cached_ch and self.username:
            auth_h = _build_digest_auth_header(cached_ch, method, path, self.username, self.password, nc=nc)
            if auth_h:
                st, body, auths = self._raw_open(
                    url, {**base_headers, "Authorization": auth_h}, timeout=timeout, method=method, req_body=req_body
                )
                if st != 401:
                    return st, body
                if auths:
                    return self._retry_with_challenges(
                        url, path, base_headers, auths, timeout, method=method, req_body=req_body
                    )

        st, body, auths = self._raw_open(url, base_headers, timeout=timeout, method=method, req_body=req_body)
        if st != 401 or not self.username:
            return st, body
        return self._retry_with_challenges(url, path, base_headers, auths, timeout, method=method, req_body=req_body)

    def _get(self, path: str, timeout: int = 8) -> tuple[int, bytes]:
        return self._request("GET", path, timeout=timeout)

    def _post(
        self,
        path: str,
        req_body: bytes,
        timeout: int = 8,
        content_type: str = "application/xml; charset=UTF-8",
    ) -> tuple[int, bytes]:
        return self._request("POST", path, timeout=timeout, req_body=req_body, content_type=content_type)

    def _retry_with_challenges(
        self,
        url: str,
        path: str,
        base_headers: dict[str, str],
        auths: list[str],
        timeout: int,
        method: str = "GET",
        req_body: bytes | None = None,
    ) -> tuple[int, bytes]:
        # Split combined WWW-Authenticate headers if both Digest and Basic are present
        challenges: list[str] = []
        for h in auths:
            if not h:
                continue
            for part in re.split(r",\s*(?=(?:Digest|Basic)\s)", h.strip(), flags=re.IGNORECASE):
                if part.strip():
                    challenges.append(part.strip())

        digest_hdrs = [c for c in challenges if c.lower().startswith("digest ")]
        basic_hdrs = [c for c in challenges if c.lower().startswith("basic")]

        # Prefer SHA-256 / MD5 Digest challenges first (standard for Hikvision V3/V4/V5)
        last_body = b""
        for ch in digest_hdrs:
            auth_h = _build_digest_auth_header(ch, method, path, self.username, self.password, nc=1)
            if not auth_h:
                continue
            st, body, _ = self._raw_open(
                url, {**base_headers, "Authorization": auth_h}, timeout=timeout, method=method, req_body=req_body
            )
            last_body = body
            if st != 401:
                with self._auth_lock:
                    self._last_digest_challenge = ch
                    self._digest_nc = 1
                return st, body

        # Fallback to HTTP Basic Auth (used by older firmware or when NVR Web Auth is set to digest/basic)
        if basic_hdrs or not digest_hdrs:
            token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
            st, body, _ = self._raw_open(
                url, {**base_headers, "Authorization": f"Basic {token}"}, timeout=timeout, method=method, req_body=req_body
            )
            last_body = body
            if st != 401:
                return st, body

        # Final fallback: Hikvision V4/V5 Web Session Login (/ISAPI/Security/sessionLogin -> WebSession cookie)
        if self._try_session_login(timeout=min(timeout, 6)):
            st, body, _ = self._raw_open(
                url, self._session_headers(base_headers), timeout=timeout, method=method, req_body=req_body
            )
            return st, body

        return 401, last_body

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
                detail = _extract_hik_xml_error(body)
                suffix = f" [{detail}]" if detail else ""
                return {"ok": False, "error": f"HTTP 401 Unauthorized (проверьте логин/пароль или права ISAPI у '{self.username}'){suffix}"}
            if status == 403:
                detail = _extract_hik_xml_error(body)
                suffix = f" [{detail}]" if detail else ""
                return {"ok": False, "error": f"HTTP 403 Forbidden для /ISAPI/System/deviceInfo (учётка '{self.username}' без прав админа){suffix}"}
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
            elif st_r in (401, 403):
                # Restricted viewer/operator accounts often lack permission to list XML channels
                # but CAN still fetch /ISAPI/Streaming/channels/{ch}01/picture directly!
                probed = self._probe_viewer_picture_channels(max_channels=max(self.channel_count_hint, 16), timeout=min(timeout, 3))
                if probed:
                    return {"ok": True, "channels": probed, "error": None}
                if st_r == 401:
                    return {"ok": False, "channels": [], "error": f"HTTP 401 Unauthorized при опросе каналов (логин '{self.username}')"}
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

    def _probe_viewer_picture_channels(self, max_channels: int = 16, timeout: int = 3) -> list[dict[str, Any]]:
        """Discover active channels via direct JPEG snapshot probing for restricted Hikvision viewer/operator logins."""
        found: list[dict[str, Any]] = []
        misses = 0
        for ch in range(1, max_channels + 1):
            ok_sid = 0
            got_auth_fail = False
            for sid in (ch * 100 + 2, ch * 100 + 1):
                try:
                    st, content = self._get(f"/ISAPI/Streaming/channels/{sid}/picture", timeout=timeout)
                    if st == 200 and content.startswith(b"\xff\xd8"):
                        ok_sid = sid
                        break
                    if st == 401:
                        got_auth_fail = True
                        break
                except Exception:
                    break
            if got_auth_fail and not found:
                return []
            if ok_sid:
                misses = 0
                found.append(
                    {
                        "channel": ch,
                        "stream_id": self.stream_id_for_channel(ch),
                        "name": f"Канал {ch:02d}",
                        "online": True,
                        "ip": "",
                        "source": "viewer_probe",
                        "raw_status": "online (viewer)",
                    }
                )
            else:
                misses += 1
                if found and misses >= 4:
                    break
                if not found and ch >= 2:
                    break
        return found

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

    @staticmethod
    def _parse_iso_dt(raw: str) -> dt.datetime | None:
        s = (raw or "").strip()
        if not s:
            return None
        try:
            if s.endswith("Z"):
                return dt.datetime.fromisoformat(s[:-1] + "+00:00")
            return dt.datetime.fromisoformat(s)
        except Exception:
            m = re.match(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", s)
            if m:
                try:
                    return dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}")
                except Exception:
                    return None
            return None

    def get_nvr_time(self, timeout: int = 4) -> tuple[dt.datetime, dt.datetime]:
        """Return (nvr_utc_aware, nvr_local_naive) from /ISAPI/System/time, falling back to PC clock."""
        fallback_utc = dt.datetime.now(dt.timezone.utc)
        fallback_local = dt.datetime.now()
        if not self.host:
            return fallback_utc, fallback_local
        try:
            st, body = self._get("/ISAPI/System/time", timeout=timeout)
            if st == 200 and body:
                root = ET.fromstring(body.decode("utf-8", errors="replace"))
                local_raw = _find_text(root, "localTime")
                parsed = self._parse_iso_dt(local_raw)
                if parsed is not None:
                    if parsed.tzinfo is not None:
                        return parsed.astimezone(dt.timezone.utc), parsed.replace(tzinfo=None)
                    return fallback_utc, parsed
        except Exception:
            pass
        return fallback_utc, fallback_local

    def parse_record_tracks_xml(self, xml_text: str) -> dict[int, dict[str, Any]]:
        """Parse /ISAPI/ContentMgmt/record/tracks into per-channel recording config (enabled/mode)."""
        root = ET.fromstring(xml_text)
        out: dict[int, dict[str, Any]] = {}
        for trk in _iter_tag(root, "Track"):
            tid_s = _find_text(trk, "id")
            if not tid_s.isdigit():
                continue
            tid = int(tid_s)
            ch = tid // 100 if tid >= 100 else tid
            if ch <= 0:
                continue
            # Prefer primary recording track (ch*100 + 1)
            if ch in out and tid % 100 != 1:
                continue
            en_raw = _find_text(trk, "enable", default="").lower()
            enabled: bool | None = None
            if en_raw in ("true", "1"):
                enabled = True
            elif en_raw in ("false", "0"):
                enabled = False
            modes: set[str] = set()
            for tag_name in ("actionRecordingMode", "recordingMode", "recordType"):
                for el in _iter_tag(trk, tag_name):
                    txt = (el.text or "").strip().upper()
                    if txt:
                        modes.add(txt)
            out[ch] = {
                "track_id": tid,
                "enabled": enabled,
                "modes": sorted(modes),
            }
        return out

    def get_record_tracks_config(self, timeout: int = 5) -> dict[int, dict[str, Any]]:
        if not self.host:
            return {}
        try:
            st, body = self._get("/ISAPI/ContentMgmt/record/tracks", timeout=timeout)
            if st == 200 and body:
                return self.parse_record_tracks_xml(body.decode("utf-8", errors="replace"))
        except Exception:
            pass
        return {}

    @staticmethod
    def _extract_playback_path(uri: str, track_id: int, raw_start: str, raw_end: str) -> str:
        """Extract safe relative RTSP playback path (/Streaming/tracks/...) without leaking credentials or host."""
        s = (uri or "").strip()
        if s:
            parsed = urllib.parse.urlparse(s)
            if parsed.path and parsed.path.startswith("/Streaming/tracks/"):
                return f"{parsed.path}?{parsed.query}" if parsed.query else parsed.path
        # Fallback synthesis if firmware omitted <playbackURI>
        def _compact_ts(raw: str) -> str:
            digits = re.sub(r"[^0-9]", "", raw or "")
            if len(digits) >= 14:
                return f"{digits[:8]}T{digits[8:14]}Z"
            return ""
        st_c = _compact_ts(raw_start)
        en_c = _compact_ts(raw_end)
        q = []
        if st_c:
            q.append(f"starttime={st_c}")
        if en_c:
            q.append(f"endtime={en_c}")
        return f"/Streaming/tracks/{track_id}/" + (("?" + "&".join(q)) if q else "")

    @staticmethod
    def _classify_record_type(meta_desc: str) -> tuple[str, str]:
        low = (meta_desc or "").lower()
        if "alarm" in low:
            return "alarm", "Тревога"
        if "motion" in low or "vca" in low or "event" in low or "smart" in low:
            return "motion", "Движение"
        if "manual" in low:
            return "manual", "Ручная"
        return "timing", "Непрерывная"

    def parse_archive_search_xml(self, xml_text: str) -> dict[str, Any]:
        """Parse /ISAPI/ContentMgmt/search response into list of recorded video segments."""
        root = ET.fromstring(xml_text)
        status_str = _find_text(root, "responseStatusStrg", default="OK").upper()
        num_s = _find_text(root, "numOfMatches", default="0")
        segments: list[dict[str, Any]] = []
        for item in _iter_tag(root, "searchMatchItem"):
            st_s = _find_text(item, "startTime")
            en_s = _find_text(item, "endTime")
            tid_s = _find_text(item, "trackID")
            ctype = _find_text(item, "contentType", default="video").lower()
            playback_uri = _find_text(item, "playbackURI")
            meta_desc = _find_text(item, "metadataDescriptor")
            rec_type, rec_label = self._classify_record_type(meta_desc)
            size_bytes = 0
            if playback_uri:
                m_sz = re.search(r"[?&]size=(\d+)", playback_uri)
                if m_sz:
                    size_bytes = int(m_sz.group(1))
            if st_s or en_s:
                tid_i = int(tid_s) if tid_s.isdigit() else 101
                segments.append(
                    {
                        "track_id": tid_s,
                        "start": st_s,
                        "end": en_s,
                        "type": ctype,
                        "record_type": rec_type,
                        "record_label": rec_label,
                        "size_bytes": size_bytes,
                        "playback_uri": playback_uri,
                        "playback_path": self._extract_playback_path(playback_uri, tid_i, st_s, en_s),
                    }
                )
        return {
            "status": status_str,
            "num_matches": int(num_s) if num_s.isdigit() else len(segments),
            "segments": segments,
        }

    def _compute_segment_age_minutes(
        self,
        raw_end: str,
        nvr_utc: dt.datetime,
        nvr_local: dt.datetime,
    ) -> tuple[int | None, str]:
        """Handle both Hikvision UTC 'Z' timestamps and local-clock-tagged-'Z' timestamps accurately."""
        parsed = self._parse_iso_dt(raw_end)
        if parsed is None:
            return None, raw_end
        candidates: list[tuple[float, str]] = []
        if parsed.tzinfo is not None:
            as_utc = parsed.astimezone(dt.timezone.utc)
            diff_utc = (nvr_utc - as_utc).total_seconds()
            if diff_utc >= -900:  # not > 15 min in the future
                # Display in NVR local timezone offset
                offset = nvr_local - nvr_utc.replace(tzinfo=None)
                disp = (as_utc.replace(tzinfo=None) + offset).strftime("%Y-%m-%d %H:%M:%S")
                candidates.append((max(0.0, diff_utc), disp))
        # Also test treating timestamp as NVR local clock (common Hikvision quirk where local time has trailing 'Z')
        naive = parsed.replace(tzinfo=None)
        diff_loc = (nvr_local - naive).total_seconds()
        if diff_loc >= -900:
            candidates.append((max(0.0, diff_loc), naive.strftime("%Y-%m-%d %H:%M:%S")))
        if not candidates:
            return 0, naive.strftime("%Y-%m-%d %H:%M:%S")
        candidates.sort(key=lambda x: x[0])
        return int(round(candidates[0][0] / 60.0)), candidates[0][1]

    def _isapi_search_track(
        self,
        track_id: int,
        start_dt: dt.datetime,
        end_dt: dt.datetime,
        max_results: int = 40,
        position: int = 0,
        timeout: int = 5,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        xml_req = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<CMSearchDescription>"
            f"<searchID>{uuid.uuid4()}</searchID>"
            f"<trackList><trackID>{track_id}</trackID></trackList>"
            "<timeSpanList><timeSpan>"
            f"<startTime>{start_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}</startTime>"
            f"<endTime>{end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}</endTime>"
            "</timeSpan></timeSpanList>"
            f"<maxResults>{max_results}</maxResults>"
            f"<searchResultPostion>{position}</searchResultPostion>"
            "<metadataList><metadataDescriptor>//recordType.meta.std-cgi.com</metadataDescriptor></metadataList>"
            "</CMSearchDescription>"
        ).encode("utf-8")
        try:
            st, body = self._post("/ISAPI/ContentMgmt/search", xml_req, timeout=timeout)
            if st != 200:
                detail = _extract_hik_xml_error(body)
                return st, None, f"HTTP {st}" + (f" ({detail})" if detail else "")
            parsed = self.parse_archive_search_xml(body.decode("utf-8", errors="replace"))
            return st, parsed, None
        except Exception as exc:
            return 0, None, redact_secrets(str(exc), self.password)

    def check_channel_recording(
        self,
        channel: int,
        nvr_utc: dt.datetime,
        nvr_local: dt.datetime,
        track_cfg: dict[str, Any] | None = None,
        window_hours: int = 24,
        active_threshold_min: int = 15,
        timeout: int = 5,
    ) -> dict[str, Any]:
        """Verify whether real video footage is being written to NVR archive HDD for one channel."""
        track_id = int(channel) * 100 + 1
        # Wide end bound covers both UTC and local-time-as-Z NVR firmwares
        end_bound = nvr_utc + dt.timedelta(hours=14)
        # 1. Fast check over last 90 minutes (avoids chronological pagination hiding newest clips!)
        recent_start = nvr_utc - dt.timedelta(minutes=90)
        st, parsed, err = self._isapi_search_track(track_id, recent_start, end_bound, max_results=40, timeout=timeout)
        if err is not None:
            return {
                "channel": int(channel),
                "track_id": track_id,
                "status": "unknown",
                "enabled": (track_cfg or {}).get("enabled"),
                "modes": (track_cfg or {}).get("modes", []),
                "segments": 0,
                "last_start": "",
                "last_end": "",
                "minutes_ago": None,
                "error": err,
                "note": f"Не удалось проверить архив: {err}",
            }

        segs = list((parsed or {}).get("segments") or [])
        # 2. If nothing in last 90m, check full 24h window to distinguish 'idle/stopped earlier' vs 'no archive at all'
        if not segs and window_hours > 2:
            st2, parsed2, err2 = self._isapi_search_track(
                track_id, nvr_utc - dt.timedelta(hours=window_hours), end_bound, max_results=40, timeout=timeout
            )
            if err2 is None and parsed2:
                segs = list(parsed2.get("segments") or [])

        enabled = (track_cfg or {}).get("enabled")
        modes = (track_cfg or {}).get("modes") or []

        if not segs:
            reason = "Запись отключена в настройках NVR" if enabled is False else f"Нет записей в архиве за {window_hours}ч"
            return {
                "channel": int(channel),
                "track_id": track_id,
                "status": "not_recording",
                "enabled": enabled,
                "modes": modes,
                "segments": 0,
                "last_start": "",
                "last_end": "",
                "minutes_ago": None,
                "error": None,
                "note": reason,
            }

        # Find newest segment by minimal non-negative age
        best_age: int | None = None
        best_end_disp = ""
        best_start_disp = ""
        for seg in segs:
            age_m, end_disp = self._compute_segment_age_minutes(seg.get("end") or seg.get("start") or "", nvr_utc, nvr_local)
            if age_m is None:
                continue
            if best_age is None or age_m < best_age:
                best_age = age_m
                best_end_disp = end_disp
                _, best_start_disp = self._compute_segment_age_minutes(seg.get("start") or "", nvr_utc, nvr_local)

        if best_age is not None and best_age <= active_threshold_min:
            short_t = best_end_disp[11:16] if len(best_end_disp) >= 16 else best_end_disp
            return {
                "channel": int(channel),
                "track_id": track_id,
                "status": "recording",
                "enabled": enabled,
                "modes": modes,
                "segments": len(segs),
                "last_start": best_start_disp,
                "last_end": best_end_disp,
                "minutes_ago": best_age,
                "error": None,
                "note": f"Запись в архив идёт (до {short_t})",
            }

        # Archive exists within 24h, but newest segment is older than threshold
        age_txt = f"{best_age} мин назад" if best_age is not None and best_age < 120 else (
            f"{round(best_age / 60, 1)} ч назад" if best_age is not None else "давно"
        )
        mode_hint = " (режим по движению/событию или остановка)" if enabled is not False else " (запись отключена в NVR)"
        return {
            "channel": int(channel),
            "track_id": track_id,
            "status": "not_recording" if enabled is False else "idle",
            "enabled": enabled,
            "modes": modes,
            "segments": len(segs),
            "last_start": best_start_disp,
            "last_end": best_end_disp,
            "minutes_ago": best_age,
            "error": None,
            "note": f"Последний фрагмент {age_txt}{mode_hint}",
        }

    def check_archive_recording(
        self,
        channels: list[dict[str, Any]] | None = None,
        window_hours: int = 24,
        active_threshold_min: int = 15,
        timeout: int = 5,
    ) -> dict[str, Any]:
        """Check archive HDD recording status across all channels of this NVR."""
        if not self.host:
            return {"ok": False, "error": "NVR host не задан", "channels": [], "summary": {}}

        ch_list = list(channels) if channels is not None else list(self.list_channels(timeout=timeout).get("channels") or [])
        if not ch_list:
            return {"ok": False, "error": "Каналы не найдены", "channels": [], "summary": {}}

        nvr_utc, nvr_local = self.get_nvr_time(timeout=min(timeout, 4))
        hdd_res = self.get_hdd_status(timeout=min(timeout, 5))
        tracks_cfg = self.get_record_tracks_config(timeout=min(timeout, 5))

        def _probe_one(ch_meta: dict[str, Any]) -> dict[str, Any]:
            ch_num = int(ch_meta["channel"])
            res = self.check_channel_recording(
                ch_num,
                nvr_utc=nvr_utc,
                nvr_local=nvr_local,
                track_cfg=tracks_cfg.get(ch_num),
                window_hours=window_hours,
                active_threshold_min=active_threshold_min,
                timeout=timeout,
            )
            res["name"] = ch_meta.get("name") or f"Камера {ch_num:02d}"
            res["ip"] = ch_meta.get("ip", "")
            res["online"] = bool(ch_meta.get("online", True))
            res["online_not_recording"] = bool(res["online"] and res["status"] == "not_recording")
            return res

        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(4, len(ch_list))) as pool:
            results = list(pool.map(_probe_one, ch_list))
        results.sort(key=lambda r: int(r["channel"]))

        rec_cnt = sum(1 for r in results if r["status"] == "recording")
        idle_cnt = sum(1 for r in results if r["status"] == "idle")
        no_rec_cnt = sum(1 for r in results if r["status"] == "not_recording")
        unk_cnt = sum(1 for r in results if r["status"] == "unknown")
        on_no_rec = sum(1 for r in results if r["online_not_recording"])
        disks = hdd_res.get("disks") or []
        bad_disks = [d for d in disks if not d.get("healthy", True)]

        return {
            "ok": unk_cnt < len(results),
            "host": self.host,
            "nvr_time": nvr_local.strftime("%Y-%m-%d %H:%M:%S"),
            "checked_at": dt.datetime.now().strftime("%H:%M:%S"),
            "window_hours": window_hours,
            "hdd": disks,
            "hdd_healthy": len(bad_disks) == 0,
            "channels": results,
            "summary": {
                "total": len(results),
                "recording": rec_cnt,
                "idle": idle_cnt,
                "not_recording": no_rec_cnt,
                "unknown": unk_cnt,
                "online_not_recording": on_no_rec,
            },
            "error": None if unk_cnt < len(results) else (results[0].get("error") if results else "ISAPI error"),
        }

    def get_archive_dates_for_month(
        self,
        channel: int,
        year: int,
        month: int,
        timeout: int = 6,
    ) -> dict[str, Any]:
        """Return list of YYYY-MM-DD dates in given month that contain real recorded footage on NVR HDD."""
        if not self.host:
            return {"ok": False, "year": year, "month": month, "dates": [], "error": "NVR host не задан"}
        track_id = int(channel) * 100 + 1
        xml_req = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<trackDailyParam>"
            f"<year>{int(year)}</year>"
            f"<monthOfYear>{int(month)}</monthOfYear>"
            "</trackDailyParam>"
        ).encode("utf-8")
        try:
            st, body = self._post(
                f"/ISAPI/ContentMgmt/record/tracks/{track_id}/dailyDistribution",
                xml_req,
                timeout=timeout,
            )
            if st == 200 and body:
                root = ET.fromstring(body.decode("utf-8", errors="replace"))
                days_out: list[dict[str, Any]] = []
                for day_el in _iter_tag(root, "day"):
                    dom_s = _find_text(day_el, "dayOfMonth")
                    rec_s = _find_text(day_el, "record", default="false").lower()
                    if dom_s.isdigit() and rec_s in ("true", "1"):
                        dom = int(dom_s)
                        if 1 <= dom <= 31:
                            rtype = _find_text(day_el, "recordType", default="timing")
                            days_out.append(
                                {
                                    "date": f"{int(year):04d}-{int(month):02d}-{dom:02d}",
                                    "day": dom,
                                    "record_type": rtype,
                                }
                            )
                days_out.sort(key=lambda x: x["date"], reverse=True)
                return {"ok": True, "year": year, "month": month, "dates": days_out, "source": "dailyDistribution", "error": None}
        except Exception:
            pass

        # Fallback: query ContentMgmt/search for the month and collect unique dates
        try:
            start_dt = dt.datetime(int(year), int(month), 1, 0, 0, 0)
            if int(month) == 12:
                end_dt = dt.datetime(int(year) + 1, 1, 1, 0, 0, 0) - dt.timedelta(seconds=1)
            else:
                end_dt = dt.datetime(int(year), int(month) + 1, 1, 0, 0, 0) - dt.timedelta(seconds=1)
            nvr_utc, nvr_local = self.get_nvr_time(timeout=min(timeout, 4))
            offset = nvr_local - nvr_utc.replace(tzinfo=None)
            st2, parsed, err = self._isapi_search_track(
                track_id, start_dt - dt.timedelta(hours=12), end_dt + dt.timedelta(hours=12), max_results=100, timeout=timeout
            )
            if err is not None:
                return {"ok": False, "year": year, "month": month, "dates": [], "error": err}
            seen: set[str] = set()
            prefix = f"{int(year):04d}-{int(month):02d}-"
            for seg in (parsed or {}).get("segments") or []:
                p = self._parse_iso_dt(seg.get("start") or seg.get("end") or "")
                if p is None:
                    continue
                naive = p.replace(tzinfo=None)
                # Shift by NVR offset if timestamp is UTC
                if offset.total_seconds() > 0 and naive <= nvr_utc.replace(tzinfo=None) + dt.timedelta(minutes=15):
                    naive = naive + offset
                dstr = naive.strftime("%Y-%m-%d")
                if dstr.startswith(prefix):
                    seen.add(dstr)
            days_out = [{"date": d, "day": int(d[-2:]), "record_type": "timing"} for d in sorted(seen, reverse=True)]
            return {"ok": True, "year": year, "month": month, "dates": days_out, "source": "search", "error": None}
        except Exception as exc:
            return {"ok": False, "year": year, "month": month, "dates": [], "error": redact_secrets(str(exc), self.password)}

    def list_archive_segments(
        self,
        channel: int,
        date_str: str,
        timeout: int = 8,
        max_segments: int = 200,
    ) -> dict[str, Any]:
        """List all recorded video segments on NVR HDD for one channel and date YYYY-MM-DD."""
        if not self.host:
            return {"ok": False, "channel": int(channel), "date": date_str, "segments": [], "error": "NVR host не задан"}
        try:
            day_date = dt.date.fromisoformat(date_str)
        except ValueError:
            return {"ok": False, "channel": int(channel), "date": date_str, "segments": [], "error": "Неверный формат даты"}

        track_id = int(channel) * 100 + 1
        nvr_utc, nvr_local = self.get_nvr_time(timeout=min(timeout, 4))
        nvr_utc_naive = nvr_utc.replace(tzinfo=None)
        offset = nvr_local - nvr_utc_naive

        day_start_local = dt.datetime(day_date.year, day_date.month, day_date.day, 0, 0, 0)
        day_end_local = dt.datetime(day_date.year, day_date.month, day_date.day, 23, 59, 59)
        # Wide search bounds to cover both UTC-Z and local-clock-Z NVR firmwares
        search_start = day_start_local - dt.timedelta(hours=14)
        search_end = day_end_local + dt.timedelta(hours=14)

        raw_segs: list[dict[str, Any]] = []
        position = 0
        for _ in range(6):
            page_sz = min(40, max_segments - len(raw_segs))
            if page_sz <= 0:
                break
            _, parsed, err = self._isapi_search_track(
                track_id, search_start, search_end, max_results=page_sz, position=position, timeout=timeout
            )
            if err is not None:
                if raw_segs:
                    break
                return {"ok": False, "channel": int(channel), "date": date_str, "segments": [], "error": err}
            batch = list((parsed or {}).get("segments") or [])
            if not batch:
                break
            raw_segs.extend(batch)
            position += len(batch)
            if (parsed or {}).get("status") != "MORE":
                break

        # Detect whether this NVR stores true UTC with 'Z' or local clock with 'Z'
        is_local_tagged_z = False
        if abs(offset.total_seconds()) > 600:
            for s in raw_segs:
                pe = self._parse_iso_dt(s.get("end") or s.get("start") or "")
                if pe is not None:
                    en_naive = pe.replace(tzinfo=None)
                    if offset.total_seconds() > 0 and en_naive > nvr_utc_naive + dt.timedelta(minutes=15):
                        is_local_tagged_z = True
                        break
                    if offset.total_seconds() < 0 and en_naive < nvr_utc_naive - dt.timedelta(minutes=15):
                        is_local_tagged_z = True
                        break

        shift = dt.timedelta(0) if is_local_tagged_z else offset
        out_segs: list[dict[str, Any]] = []
        total_dur = 0

        for idx, seg in enumerate(raw_segs):
            ps = self._parse_iso_dt(seg.get("start") or "")
            pe = self._parse_iso_dt(seg.get("end") or "")
            if ps is None or pe is None:
                continue
            st_raw_naive = ps.replace(tzinfo=None)
            en_raw_naive = pe.replace(tzinfo=None)
            st_loc = st_raw_naive + shift
            en_loc = en_raw_naive + shift
            if en_loc < day_start_local or st_loc > day_end_local:
                continue

            # Clamp display bounds to the selected calendar day for clean 00:00..24:00 timeline
            vis_start = max(st_loc, day_start_local)
            vis_end = min(en_loc, day_end_local + dt.timedelta(seconds=1))
            start_sec = int((vis_start - day_start_local).total_seconds())
            end_sec = max(start_sec + 1, int((vis_end - day_start_local).total_seconds()))
            dur_sec = max(1, int((en_loc - st_loc).total_seconds()))
            total_dur += max(1, end_sec - start_sec)

            size_b = int(seg.get("size_bytes") or 0)
            out_segs.append(
                {
                    "id": f"{channel}_{idx}_{start_sec}",
                    "channel": int(channel),
                    "track_id": track_id,
                    "start_local": st_loc.strftime("%Y-%m-%d %H:%M:%S"),
                    "end_local": en_loc.strftime("%Y-%m-%d %H:%M:%S"),
                    "start_hms": vis_start.strftime("%H:%M:%S"),
                    "end_hms": (vis_end - dt.timedelta(seconds=1) if vis_end > day_end_local else vis_end).strftime("%H:%M:%S"),
                    "raw_start": seg.get("start", ""),
                    "raw_end": seg.get("end", ""),
                    "raw_shift_sec": int(shift.total_seconds()),
                    "start_sec": start_sec,
                    "end_sec": min(86400, end_sec),
                    "duration_sec": dur_sec,
                    "timeline_left_pct": round(start_sec / 864.0, 3),
                    "timeline_width_pct": round(max(0.25, (min(86400, end_sec) - start_sec) / 864.0), 3),
                    "record_type": seg.get("record_type", "timing"),
                    "record_label": seg.get("record_label", "Непрерывная"),
                    "size_bytes": size_b,
                    "size_mb": round(size_b / (1024 * 1024), 1) if size_b > 0 else None,
                    "playback_path": seg.get("playback_path", ""),
                }
            )

        out_segs.sort(key=lambda x: x["start_sec"])
        merged_bars = self.merge_continuous_bars(out_segs, gap_tolerance_sec=15)
        return {
            "ok": True,
            "channel": int(channel),
            "date": date_str,
            "nvr_time": nvr_local.strftime("%Y-%m-%d %H:%M:%S"),
            "raw_shift_sec": int(shift.total_seconds()),
            "total_duration_sec": total_dur,
            "count": len(out_segs),
            "segments": out_segs,
            "merged_bars": merged_bars,
            "has_timing": any(s["record_type"] == "timing" for s in out_segs),
            "has_motion": any(s["record_type"] == "motion" for s in out_segs),
            "error": None,
        }

    @staticmethod
    def merge_continuous_bars(segments: list[dict[str, Any]], gap_tolerance_sec: int = 15) -> list[dict[str, Any]]:
        """Merge contiguous/overlapping recording slices into clean continuous 24h bars."""
        if not segments:
            return []
        ordered = sorted(segments, key=lambda x: (int(x.get("start_sec", 0)), int(x.get("end_sec", 0))))
        merged: list[dict[str, Any]] = []
        for s in ordered:
            st = max(0, min(86399, int(s.get("start_sec", 0))))
            en = max(st + 1, min(86400, int(s.get("end_sec", st + 1))))
            rtype = str(s.get("record_type") or "timing")
            if merged and st <= merged[-1]["end_sec"] + gap_tolerance_sec and merged[-1]["record_type"] == rtype:
                merged[-1]["end_sec"] = max(merged[-1]["end_sec"], en)
                merged[-1]["count"] += 1
            else:
                merged.append({"start_sec": st, "end_sec": en, "record_type": rtype, "count": 1})
        for bar in merged:
            dur = max(1, bar["end_sec"] - bar["start_sec"])
            bar["timeline_left_pct"] = round(bar["start_sec"] / 864.0, 3)
            bar["timeline_width_pct"] = round(max(0.22, dur / 864.0), 3)
        return merged

    def list_archive_grid_summary(
        self,
        channels: list[dict[str, Any]] | None,
        date_str: str,
        timeout: int = 6,
    ) -> dict[str, Any]:
        """Fetch continuous timeline bars across ALL channels of this NVR in parallel for multi-camera archive grid."""
        if not self.host:
            return {"ok": False, "date": date_str, "per_channel": {}, "combined_bars": [], "error": "NVR host не задан"}
        ch_list = list(channels) if channels is not None else list(self.list_channels(timeout=timeout).get("channels") or [])
        if not ch_list:
            return {"ok": False, "date": date_str, "per_channel": {}, "combined_bars": [], "error": "Каналы не найдены"}

        def _one(ch_meta: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            ch_num = int(ch_meta["channel"])
            r = self.list_archive_segments(ch_num, date_str, timeout=timeout, max_segments=120)
            return ch_num, r

        per_ch: dict[int, dict[str, Any]] = {}
        all_segs_union: list[dict[str, Any]] = []
        raw_shift_sec = 0
        any_ok = False
        with ThreadPoolExecutor(max_workers=min(4, len(ch_list))) as pool:
            for ch_num, res in pool.map(_one, ch_list):
                if res.get("ok"):
                    any_ok = True
                    if res.get("raw_shift_sec"):
                        raw_shift_sec = int(res["raw_shift_sec"])
                per_ch[ch_num] = res
                all_segs_union.extend(res.get("segments") or [])

        # Combined continuous timeline bar across all cameras on this NVR
        combined_bars = self.merge_continuous_bars(
            [{**s, "record_type": "timing"} for s in all_segs_union],
            gap_tolerance_sec=20,
        )
        return {
            "ok": any_ok,
            "date": date_str,
            "raw_shift_sec": raw_shift_sec,
            "per_channel": {str(k): v for k, v in sorted(per_ch.items())},
            "combined_bars": combined_bars,
            "total_segments": len(all_segs_union),
            "error": None if any_ok else "Не удалось получить архив с NVR",
        }

    def download_archive_clip(self, playback_path: str, timeout: int = 30) -> tuple[int, bytes, str]:
        """Download recorded clip bytes from NVR via /ISAPI/ContentMgmt/download."""
        if not self.host:
            return 400, b"", "NVR host не задан"
        clean_path = (playback_path or "").strip()
        if not clean_path.startswith("/Streaming/tracks/"):
            return 400, b"", "Некорректный путь записи архива"
        full_uri = f"rtsp://{self.host}:{self.rtsp_port}{clean_path}"
        xml_req = (
            '<?xml version="1.0" encoding="utf-8"?>'
            "<downloadRequest>"
            f"<playbackURI>{_xml_escape(full_uri)}</playbackURI>"
            "</downloadRequest>"
        ).encode("utf-8")
        for method in ("POST", "GET"):
            try:
                st, body = self._request(
                    method,
                    "/ISAPI/ContentMgmt/download",
                    timeout=timeout,
                    req_body=xml_req,
                    content_type="application/xml; charset=UTF-8",
                )
                if st == 200 and len(body) > 256:
                    return 200, body, ""
                if method == "POST" and st in (400, 405, 501):
                    continue
                detail = _extract_hik_xml_error(body)
                return st, b"", f"HTTP {st}" + (f" ({detail})" if detail else "")
            except Exception as exc:
                if method == "GET":
                    return 502, b"", redact_secrets(str(exc), self.password)
        return 502, b"", "Не удалось скачать клип с регистратора"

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
        cached_sid = self._working_stream_ids.get((channel, stream))
        candidates: list[int] = []
        for s in (cached_sid, primary, secondary, channel):
            if s and s > 0 and s not in candidates:
                candidates.append(s)

        last_err = "ISAPI unavailable"
        for sid in candidates:
            try:
                status, content = self._get(f"/ISAPI/Streaming/channels/{sid}/picture", timeout=timeout)
                if status == 200 and content.startswith(b"\xff\xd8"):
                    self._working_stream_ids[(channel, stream)] = sid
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
        interval = 1.0 / max(0.5, min(target_fps, 15.0))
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
