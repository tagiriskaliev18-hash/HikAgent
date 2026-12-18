"""Pure-stdlib RTSP-over-TCP (RFC 2326) H.264/H.265 streamer for zero-dependency 25 FPS browser WebCodecs.

Pulls raw H.264 (RFC 6184) / H.265 (RFC 7798) Access Units directly from Hikvision NVR RTSP port 554
without ffmpeg, pip packages, or video re-encoding (<1% CPU even for 10+ cameras), and fans out
frames to multiplexed browser HTTP subscribers with automatic idle cleanup.
"""

from __future__ import annotations

import base64
import hashlib
import os
import queue
import re
import socket
import struct
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

START_CODE = b"\x00\x00\x00\x01"
_AUTH_PARAM_RE = re.compile(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))')

MSG_HEARTBEAT = 0
MSG_CONFIG = 1
MSG_FRAME = 2
MSG_ERROR = 3
MSG_EOF = 4


def pack_mux_packet(msg_type: int, cam_idx: int, flags: int, ts_ms: int, payload: bytes) -> bytes:
    """12-byte big-endian binary header: [msg_type:u8][cam_idx:u8][flags:u16][ts_ms:u32][len:u32] + payload."""
    return struct.pack("!BBHII", msg_type & 0xFF, cam_idx & 0xFF, flags & 0xFFFF, ts_ms & 0xFFFFFFFF, len(payload)) + payload


def _build_rtsp_auth(challenge: str, method: str, uri: str, username: str, password: str) -> str:
    low = (challenge or "").strip().lower()
    if low.startswith("digest "):
        params: dict[str, str] = {}
        for m in _AUTH_PARAM_RE.finditer(challenge):
            params[m.group(1).lower()] = m.group(2) if m.group(2) is not None else (m.group(3) or "")
        realm = params.get("realm", "")
        nonce = params.get("nonce", "")
        alg_raw = (params.get("algorithm") or "MD5").strip()
        alg = alg_raw.upper()
        if alg in ("SHA-256", "SHA256", "SHA-256-SESS"):
            hfn = lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()
        else:
            hfn = lambda s: hashlib.md5(s.encode("utf-8")).hexdigest()
        cnonce = os.urandom(8).hex()
        ha1 = hfn(f"{username}:{realm}:{password}")
        if alg.endswith("-SESS"):
            ha1 = hfn(f"{ha1}:{nonce}:{cnonce}")
        ha2 = hfn(f"{method.upper()}:{uri}")
        qop_list = [q.strip() for q in (params.get("qop") or "").split(",") if q.strip()]
        qop = "auth" if "auth" in qop_list else (qop_list[0] if qop_list else "")
        if qop:
            nc = "00000001"
            resp = hfn(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}")
            parts = [
                f'username="{username}"',
                f'realm="{realm}"',
                f'nonce="{nonce}"',
                f'uri="{uri}"',
                f'response="{resp}"',
                f"qop={qop}",
                f"nc={nc}",
                f'cnonce="{cnonce}"',
            ]
        else:
            resp = hfn(f"{ha1}:{nonce}:{ha2}")
            parts = [
                f'username="{username}"',
                f'realm="{realm}"',
                f'nonce="{nonce}"',
                f'uri="{uri}"',
                f'response="{resp}"',
            ]
        if params.get("algorithm"):
            parts.append(f"algorithm={alg_raw}")
        if params.get("opaque"):
            parts.append(f'opaque="{params["opaque"]}"')
        return "Digest " + ", ".join(parts)

    tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
    return f"Basic {tok}"


def _strip_emulation_prevention(data: bytes) -> bytes:
    """Convert NAL unit bytes to RBSP by stripping H.264/H.265 0x00 0x00 0x03 emulation prevention bytes."""
    out = bytearray()
    n = len(data)
    i = 0
    while i < n:
        if i + 2 < n and data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 3:
            out.append(0)
            out.append(0)
            i += 3
        else:
            out.append(data[i])
            i += 1
    return bytes(out)


def h264_codec_string_from_sps(sps: bytes) -> str:
    rbsp = _strip_emulation_prevention(sps) if sps else b""
    if len(rbsp) >= 4:
        return f"avc1.{rbsp[1]:02x}{rbsp[2]:02x}{rbsp[3]:02x}"
    return "avc1.42e01e"


def _reverse_bits32(v: int) -> int:
    out = 0
    for _ in range(32):
        out = (out << 1) | (v & 1)
        v >>= 1
    return out


def h265_codec_string_from_sps(sps: bytes) -> str:
    # ISO/IEC 14496-15 / WebCodecs HEVC codec string from RBSP bytes (strips 0x00 0x00 0x03 first)
    rbsp = _strip_emulation_prevention(sps) if sps else b""
    if len(rbsp) >= 15:
        profile_space = (rbsp[3] >> 6) & 0x03
        tier_flag = "H" if ((rbsp[3] >> 5) & 0x01) else "L"
        profile_idc = rbsp[3] & 0x1F
        compat_raw = struct.unpack("!I", rbsp[4:8])[0]
        compat_rev = _reverse_bits32(compat_raw)
        level_idc = rbsp[14]
        space_str = ["", "A", "B", "C"][profile_space]
        if 1 <= profile_idc <= 10 and 30 <= level_idc <= 186:
            compat_hex = f"{compat_rev:X}" if compat_rev else "6"
            c0 = rbsp[8] if rbsp[8] else 0xB0
            return f"hev1.{space_str}{profile_idc}.{compat_hex}.{tier_flag}{level_idc}.{c0:02X}"
    return "hev1.1.6.L120.B0"


def _build_config_json(depack: "RtpVideoDepacketizer") -> bytes:
    import json

    obj: dict[str, Any] = {"codec": depack.codec_string, "raw_codec": depack.codec}
    if depack.vps:
        obj["vps_b64"] = base64.b64encode(depack.vps).decode("ascii")
    if depack.sps:
        obj["sps_b64"] = base64.b64encode(depack.sps).decode("ascii")
    if depack.pps:
        obj["pps_b64"] = base64.b64encode(depack.pps).decode("ascii")
    return json.dumps(obj).encode("utf-8")


def parse_sdp_video_track(sdp_text: str, base_url: str) -> dict[str, Any]:
    """Extract video track control URL, RTP payload type, codec (h264/h265), and sprop parameter sets."""
    in_video = False
    pt = 96
    codec = "h264"
    clock_rate = 90000
    control = ""
    sps: bytes = b""
    pps: bytes = b""
    vps: bytes = b""

    for raw_line in (sdp_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("m="):
            in_video = line.lower().startswith("m=video ")
            if in_video:
                parts = line.split()
                if len(parts) >= 4 and parts[3].isdigit():
                    pt = int(parts[3])
            continue
        if not in_video:
            continue

        if line.startswith("a=rtpmap:"):
            # Example: a=rtpmap:96 H264/90000
            m = re.match(r"a=rtpmap:(\d+)\s+([A-Za-z0-9_-]+)/(\d+)", line)
            if m:
                enc = m.group(2).upper()
                if enc in ("H264", "AVC"):
                    pt = int(m.group(1))
                    codec = "h264"
                    clock_rate = int(m.group(3)) or 90000
                elif enc in ("H265", "HEVC"):
                    pt = int(m.group(1))
                    codec = "h265"
                    clock_rate = int(m.group(3)) or 90000
        elif line.startswith("a=control:"):
            control = line.split(":", 1)[1].strip()
        elif line.startswith("a=fmtp:"):
            m_pt = re.match(r"a=fmtp:(\d+)\s+(.*)", line)
            if m_pt and int(m_pt.group(1)) == pt:
                rest = m_pt.group(2)
                for kv in rest.split(";"):
                    kv = kv.strip()
                    if "=" not in kv:
                        continue
                    k, v = kv.split("=", 1)
                    kl = k.strip().lower()
                    v = v.strip()
                    if kl == "sprop-parameter-sets":
                        sets = [s.strip() for s in v.split(",") if s.strip()]
                        for s_b64 in sets:
                            try:
                                raw_nal = base64.b64decode(s_b64)
                            except Exception:
                                continue
                            if not raw_nal:
                                continue
                            nt = raw_nal[0] & 0x1F
                            if nt == 7:
                                sps = raw_nal
                            elif nt == 8:
                                pps = raw_nal
                    elif kl == "sprop-vps":
                        try:
                            vps = base64.b64decode(v)
                        except Exception:
                            pass
                    elif kl == "sprop-sps":
                        try:
                            sps = base64.b64decode(v)
                        except Exception:
                            pass
                    elif kl == "sprop-pps":
                        try:
                            pps = base64.b64decode(v)
                        except Exception:
                            pass

    if control.lower().startswith("rtsp://"):
        track_url = control
    elif control:
        track_url = base_url.rstrip("/") + "/" + control.lstrip("/")
    else:
        track_url = base_url

    codec_str = h265_codec_string_from_sps(sps) if codec == "h265" else h264_codec_string_from_sps(sps)
    return {
        "pt": pt,
        "codec": codec,
        "codec_string": codec_str,
        "clock_rate": clock_rate,
        "track_url": track_url,
        "vps": vps,
        "sps": sps,
        "pps": pps,
    }


class RtpVideoDepacketizer:
    """Reassembles RFC 6184 H.264 & RFC 7798 H.265 RTP packets into complete Annex-B Access Units."""

    def __init__(self, codec: str = "h264", vps: bytes = b"", sps: bytes = b"", pps: bytes = b""):
        self.codec = codec.lower()
        self.vps = vps
        self.sps = sps
        self.pps = pps
        self.codec_string = h265_codec_string_from_sps(sps) if self.codec == "h265" else h264_codec_string_from_sps(sps)
        self._fu_buf = bytearray()
        self._fu_active = False
        self._cur_ts: int | None = None
        self._cur_nals: list[bytes] = []
        self._base_rtp_ts: int | None = None
        self._last_seq: int | None = None
        self._au_corrupt: bool = False

    def _rtp_ts_to_ms(self, rtp_ts: int) -> int:
        if self._base_rtp_ts is None:
            self._base_rtp_ts = rtp_ts
            return 0
        delta = (rtp_ts - self._base_rtp_ts) & 0xFFFFFFFF
        if delta > 0x80000000:
            self._base_rtp_ts = rtp_ts
            return 0
        return int((delta * 1000) // 90000)

    def _extract_h264_nals(self, payload: bytes) -> list[bytes]:
        if not payload:
            return []
        nt = payload[0] & 0x1F
        if 1 <= nt <= 23:
            self._fu_active = False
            self._fu_buf.clear()
            return [payload]
        if nt == 24:  # STAP-A
            self._fu_active = False
            self._fu_buf.clear()
            out: list[bytes] = []
            off = 1
            n = len(payload)
            while off + 2 <= n:
                sz = struct.unpack("!H", payload[off : off + 2])[0]
                off += 2
                if sz > 0 and off + sz <= n:
                    out.append(payload[off : off + sz])
                off += sz
            return out
        if nt == 28 and len(payload) >= 2:  # FU-A
            fu_ind = payload[0]
            fu_hdr = payload[1]
            start = bool(fu_hdr & 0x80)
            end = bool(fu_hdr & 0x40)
            real_nt = fu_hdr & 0x1F
            if start:
                self._fu_buf.clear()
                self._fu_buf.append((fu_ind & 0xE0) | real_nt)
                self._fu_buf.extend(payload[2:])
                self._fu_active = True
            elif self._fu_active:
                self._fu_buf.extend(payload[2:])
            if end and self._fu_active:
                nal = bytes(self._fu_buf)
                self._fu_buf.clear()
                self._fu_active = False
                return [nal]
            return []
        return []

    def _extract_h265_nals(self, payload: bytes) -> list[bytes]:
        if len(payload) < 2:
            return []
        nt = (payload[0] >> 1) & 0x3F
        if nt < 48:
            self._fu_active = False
            self._fu_buf.clear()
            return [payload]
        if nt == 48:  # Aggregation Packet (AP)
            self._fu_active = False
            self._fu_buf.clear()
            out: list[bytes] = []
            off = 2
            n = len(payload)
            while off + 2 <= n:
                sz = struct.unpack("!H", payload[off : off + 2])[0]
                off += 2
                if sz > 0 and off + sz <= n:
                    out.append(payload[off : off + sz])
                off += sz
            return out
        if nt == 49 and len(payload) >= 3:  # Fragmentation Unit (FU)
            fu_hdr = payload[2]
            start = bool(fu_hdr & 0x80)
            end = bool(fu_hdr & 0x40)
            real_nt = fu_hdr & 0x3F
            if start:
                self._fu_buf.clear()
                b0 = (payload[0] & 0x81) | ((real_nt & 0x3F) << 1)
                self._fu_buf.append(b0)
                self._fu_buf.append(payload[1])
                self._fu_buf.extend(payload[3:])
                self._fu_active = True
            elif self._fu_active:
                self._fu_buf.extend(payload[3:])
            if end and self._fu_active:
                nal = bytes(self._fu_buf)
                self._fu_buf.clear()
                self._fu_active = False
                return [nal]
            return []
        return []

    def _flush_au(self) -> tuple[bytes, bool, int] | None:
        was_corrupt = self._au_corrupt
        self._au_corrupt = False
        if not self._cur_nals or self._cur_ts is None:
            self._cur_nals.clear()
            return None
        nals = self._cur_nals
        ts_ms = self._rtp_ts_to_ms(self._cur_ts)
        self._cur_nals = []

        is_key = False
        has_vcl = False
        non_param_nals: list[bytes] = []

        for nal in nals:
            if not nal:
                continue
            if self.codec == "h264":
                nt = nal[0] & 0x1F
                if nt == 7:
                    self.sps = nal
                    self.codec_string = h264_codec_string_from_sps(nal)
                elif nt == 8:
                    self.pps = nal
                elif nt == 5:
                    is_key = True
                    has_vcl = True
                    non_param_nals.append(nal)
                elif nt in (1, 2, 3, 4):
                    has_vcl = True
                    non_param_nals.append(nal)
                else:
                    non_param_nals.append(nal)
            else:
                if len(nal) < 2:
                    continue
                nt = (nal[0] >> 1) & 0x3F
                if nt == 32:
                    self.vps = nal
                elif nt == 33:
                    self.sps = nal
                    self.codec_string = h265_codec_string_from_sps(nal)
                elif nt == 34:
                    self.pps = nal
                elif 16 <= nt <= 21:
                    is_key = True
                    has_vcl = True
                    non_param_nals.append(nal)
                elif nt <= 15:
                    has_vcl = True
                    non_param_nals.append(nal)
                else:
                    non_param_nals.append(nal)

        if was_corrupt or not has_vcl:
            return None

        # Never emit a keyframe before SPS+PPS are known (prevents WebCodecs green/corrupt decode)
        if is_key and (not self.sps or not self.pps):
            return None

        buf = bytearray()
        if is_key:
            # Always place parameter sets in canonical order at the start of every keyframe AU
            if self.codec == "h265" and self.vps:
                buf.extend(START_CODE)
                buf.extend(self.vps)
            if self.sps:
                buf.extend(START_CODE)
                buf.extend(self.sps)
            if self.pps:
                buf.extend(START_CODE)
                buf.extend(self.pps)
        for nal in non_param_nals:
            if nal:
                buf.extend(START_CODE)
                buf.extend(nal)
        return bytes(buf), is_key, ts_ms

    def feed_rtp(self, rtp_packet: bytes, expected_pt: int | None = None) -> list[tuple[bytes, bool, int]]:
        """Feed one raw RTP packet; returns list of completed (annexb_au, is_keyframe, ts_ms)."""
        if len(rtp_packet) < 12:
            return []
        b0, b1 = rtp_packet[0], rtp_packet[1]
        if ((b0 >> 6) & 3) != 2:
            return []
        pt = b1 & 0x7F
        if expected_pt is not None and pt != expected_pt:
            return []
        marker = bool(b1 & 0x80)
        cc = b0 & 0x0F
        ext = bool(b0 & 0x10)
        pad = bool(b0 & 0x20)
        seq = struct.unpack("!H", rtp_packet[2:4])[0]
        rtp_ts = struct.unpack("!I", rtp_packet[4:8])[0]

        off = 12 + 4 * cc
        if ext:
            if off + 4 > len(rtp_packet):
                return []
            ext_words = struct.unpack("!H", rtp_packet[off + 2 : off + 4])[0]
            off += 4 + 4 * ext_words
        end = len(rtp_packet)
        if pad and end > off:
            pad_len = rtp_packet[-1]
            if 0 < pad_len <= (end - off):
                end -= pad_len
        if off >= end:
            return []

        payload = rtp_packet[off:end]
        out: list[tuple[bytes, bool, int]] = []
        seq_gap = self._last_seq is not None and seq != ((self._last_seq + 1) & 0xFFFF)
        self._last_seq = seq

        if self._cur_ts is not None and rtp_ts != self._cur_ts:
            if self._cur_nals:
                flushed = self._flush_au()
                if flushed:
                    out.append(flushed)
            self._fu_active = False
            self._fu_buf.clear()
            self._au_corrupt = False
        elif seq_gap and self._fu_active:
            # Missing RTP fragment inside current FU-A/FU: discard partial NAL & mark AU corrupt
            self._fu_active = False
            self._fu_buf.clear()
            self._au_corrupt = True
        self._cur_ts = rtp_ts

        nals = self._extract_h265_nals(payload) if self.codec == "h265" else self._extract_h264_nals(payload)
        if nals:
            self._cur_nals.extend(nals)
        if marker and self._cur_nals:
            flushed = self._flush_au()
            if flushed:
                out.append(flushed)
        return out


class _BufferedSocketReader:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()

    def _fill(self, min_bytes: int = 1) -> bool:
        while len(self.buf) < min_bytes:
            chunk = self.sock.recv(16384)
            if not chunk:
                return False
            self.buf.extend(chunk)
        return True

    def read_exact(self, n: int) -> bytes | None:
        if not self._fill(n):
            return None
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def read_rtsp_response(self) -> tuple[int, dict[str, str], list[str], bytes]:
        while True:
            idx = self.buf.find(b"\r\n\r\n")
            if idx >= 0:
                head_raw = bytes(self.buf[:idx]).decode("utf-8", errors="replace")
                del self.buf[: idx + 4]
                break
            if not self._fill(len(self.buf) + 1):
                raise EOFError("RTSP connection closed while reading headers")

        lines = head_raw.splitlines()
        if not lines:
            raise ValueError("Empty RTSP response")
        m = re.match(r"RTSP/\d\.\d\s+(\d+)", lines[0].strip())
        status = int(m.group(1)) if m else 0
        headers: dict[str, str] = {}
        www_auths: list[str] = []
        for ln in lines[1:]:
            if ":" not in ln:
                continue
            k, v = ln.split(":", 1)
            kl = k.strip().lower()
            val = v.strip()
            if kl == "www-authenticate":
                www_auths.append(val)
            headers[kl] = val
        clen = int(headers.get("content-length") or 0)
        body = b""
        if clen > 0:
            got = self.read_exact(clen)
            if got is None:
                raise EOFError("RTSP connection closed while reading body")
            body = got
        return status, headers, www_auths, body

    def read_interleaved_packet(self) -> tuple[int, bytes] | None:
        """Read next RTP/RTCP TCP-interleaved packet; silently skip interleaved RTSP keep-alive replies."""
        while True:
            if not self._fill(1):
                return None
            if self.buf[0] == 0x24:  # '$'
                hdr = self.read_exact(4)
                if not hdr:
                    return None
                ch = hdr[1]
                length = struct.unpack("!H", hdr[2:4])[0]
                if length == 0:
                    continue
                pkt = self.read_exact(length)
                if pkt is None:
                    return None
                return ch, pkt
            # Handle interleaved RTSP/1.0 response to periodic keep-alive
            if self.buf.startswith(b"RTSP/"):
                try:
                    self.read_rtsp_response()
                except Exception:
                    return None
                continue
            # Resync to next '$' marker
            pos = self.buf.find(b"$")
            if pos < 0:
                self.buf.clear()
            else:
                del self.buf[:pos]


@dataclass
class _Subscriber:
    cam_idx: int
    out_q: queue.Queue[tuple[int, int, int, int, bytes]]
    got_config: bool = False
    got_keyframe: bool = False


class _RtspChannelWorker:
    """One shared RTSP/TCP connection per (host, port, stream_id) feeding any number of browser subscribers."""

    def __init__(self, host: str, port: int, username: str, password: str, stream_urls: list[str], on_idle: Any = None):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.stream_urls = stream_urls
        self._on_idle = on_idle
        self._lock = threading.Lock()
        self._subs: list[_Subscriber] = []
        self._stop = threading.Event()
        self._last_codec_json: bytes = b""
        self._last_raw_codec: str = "h264"
        self._last_keyframe: tuple[bytes, int] | None = None
        self._deltas_since_key: int = 0
        self._last_error: str = ""
        self._started = False
        self._thread = threading.Thread(target=self._run, daemon=True)

    def subscribe(self, cam_idx: int, out_q: queue.Queue[tuple[int, int, int, int, bytes]]) -> _Subscriber:
        sub = _Subscriber(cam_idx=cam_idx, out_q=out_q)
        with self._lock:
            self._subs.append(sub)
            if not self._started:
                self._started = True
                self._thread.start()
            if self._last_codec_json:
                sub.got_config = self._push_to_sub(sub, MSG_CONFIG, 0, 0, self._last_codec_json)
            if self._last_keyframe is not None and self._deltas_since_key == 0:
                kf_bytes, kf_ts = self._last_keyframe
                flags = 1 | (2 if self._last_raw_codec == "h265" else 0)
                sub.got_keyframe = self._push_to_sub(sub, MSG_FRAME, flags, kf_ts, kf_bytes)
            elif self._last_error:
                self._push_to_sub(sub, MSG_ERROR, 0, 0, self._last_error.encode("utf-8"))
        return sub

    def unsubscribe(self, sub: _Subscriber) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)

    def _push_to_sub(self, sub: _Subscriber, msg_type: int, flags: int, ts_ms: int, payload: bytes) -> bool:
        item = (msg_type, sub.cam_idx, flags, ts_ms, payload)
        try:
            sub.out_q.put_nowait(item)
            return True
        except queue.Full:
            # Never evict from shared out_q (would corrupt other cameras in the mux stream!).
            # Instead, invalidate this subscriber's GOP so it cleanly resyncs on the next complete IDR keyframe.
            if msg_type == MSG_FRAME:
                sub.got_keyframe = False
            elif msg_type == MSG_CONFIG:
                sub.got_config = False
            return False

    def _broadcast_config_bytes(self, payload: bytes, raw_codec: str) -> None:
        with self._lock:
            self._last_codec_json = payload
            self._last_raw_codec = raw_codec
            self._last_error = ""
            for sub in list(self._subs):
                sub.got_config = self._push_to_sub(sub, MSG_CONFIG, 0, 0, payload)

    def _broadcast_frame(self, au: bytes, is_key: bool, ts_ms: int, raw_codec: str) -> None:
        flags = (1 if is_key else 0) | (2 if raw_codec == "h265" else 0)
        with self._lock:
            if is_key:
                self._last_keyframe = (au, ts_ms)
                self._deltas_since_key = 0
            else:
                self._deltas_since_key += 1
            for sub in list(self._subs):
                if not sub.got_config and self._last_codec_json:
                    sub.got_config = self._push_to_sub(sub, MSG_CONFIG, 0, 0, self._last_codec_json)
                if not sub.got_keyframe:
                    if not is_key:
                        continue
                    sub.got_keyframe = self._push_to_sub(sub, MSG_FRAME, flags, ts_ms, au)
                else:
                    self._push_to_sub(sub, MSG_FRAME, flags, ts_ms, au)

    def _broadcast_error(self, msg: str) -> None:
        payload = msg.encode("utf-8", errors="replace")
        with self._lock:
            self._last_error = msg
            for sub in list(self._subs):
                self._push_to_sub(sub, MSG_ERROR, 0, 0, payload)

    def _rtsp_request(
        self,
        sock: socket.socket,
        reader: _BufferedSocketReader,
        cseq: int,
        method: str,
        url: str,
        extra_headers: dict[str, str] | None = None,
        auth_challenge: str = "",
    ) -> tuple[int, dict[str, str], list[str], bytes, str]:
        hdrs = {"CSeq": str(cseq), "User-Agent": "HikAgent/3.0"}
        if extra_headers:
            hdrs.update(extra_headers)
        if auth_challenge and self.username:
            hdrs["Authorization"] = _build_rtsp_auth(auth_challenge, method, url, self.username, self.password)
        raw = f"{method} {url} RTSP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        sock.sendall(raw.encode("utf-8"))
        st, rh, www, body = reader.read_rtsp_response()
        if st == 401 and www and self.username:
            # Prefer Digest over Basic
            chosen = next((w for w in www if w.lower().startswith("digest ")), www[0])
            cseq += 1
            hdrs["CSeq"] = str(cseq)
            hdrs["Authorization"] = _build_rtsp_auth(chosen, method, url, self.username, self.password)
            raw2 = f"{method} {url} RTSP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
            sock.sendall(raw2.encode("utf-8"))
            st, rh, www, body = reader.read_rtsp_response()
            return st, rh, www, body, chosen
        return st, rh, www, body, auth_challenge

    def _stream_once(self, rtsp_url: str) -> str | None:
        sock = socket.create_connection((self.host, self.port), timeout=5.0)
        sock.settimeout(6.0)
        try:
            reader = _BufferedSocketReader(sock)
            cseq = 1
            auth_ch = ""

            st, rh, _, body, auth_ch = self._rtsp_request(
                sock, reader, cseq, "DESCRIBE", rtsp_url, {"Accept": "application/sdp"}, auth_ch
            )
            cseq += 2
            if st != 200:
                return f"RTSP DESCRIBE HTTP {st}"

            content_base = rh.get("content-base") or rtsp_url
            sdp = parse_sdp_video_track(body.decode("utf-8", errors="replace"), content_base)
            track_url = sdp["track_url"]

            st, rh, _, _, auth_ch = self._rtsp_request(
                sock,
                reader,
                cseq,
                "SETUP",
                track_url,
                {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"},
                auth_ch,
            )
            cseq += 2
            if st != 200:
                return f"RTSP SETUP HTTP {st}"

            session_hdr = (rh.get("session") or "").split(";", 1)[0].strip()
            transport = rh.get("transport") or ""
            m_int = re.search(r"interleaved=(\d+)", transport)
            rtp_channel = int(m_int.group(1)) if m_int else 0

            play_hdrs = {"Range": "npt=0.000-"}
            if session_hdr:
                play_hdrs["Session"] = session_hdr
            st, _, _, _, auth_ch = self._rtsp_request(sock, reader, cseq, "PLAY", rtsp_url, play_hdrs, auth_ch)
            cseq += 2
            if st != 200:
                return f"RTSP PLAY HTTP {st}"

            depack = RtpVideoDepacketizer(codec=sdp["codec"], vps=sdp["vps"], sps=sdp["sps"], pps=sdp["pps"])
            last_cfg_sig = (depack.codec_string, depack.vps, depack.sps, depack.pps)
            self._broadcast_config_bytes(_build_config_json(depack), depack.codec)

            sock.settimeout(4.0)
            last_keepalive = time.monotonic()
            idle_since: float | None = None

            while not self._stop.is_set():
                with self._lock:
                    has_subs = bool(self._subs)
                if not has_subs:
                    if idle_since is None:
                        idle_since = time.monotonic()
                    elif time.monotonic() - idle_since > 4.0:
                        return None
                else:
                    idle_since = None

                now = time.monotonic()
                if session_hdr and now - last_keepalive > 25.0:
                    last_keepalive = now
                    try:
                        ka_hdr = f"OPTIONS {rtsp_url} RTSP/1.0\r\nCSeq: {cseq}\r\nSession: {session_hdr}\r\nUser-Agent: HikAgent/3.0\r\n\r\n"
                        cseq += 1
                        sock.sendall(ka_hdr.encode("utf-8"))
                    except OSError:
                        return "RTSP keepalive disconnected"

                try:
                    pkt_res = reader.read_interleaved_packet()
                except socket.timeout:
                    continue
                if pkt_res is None:
                    return "RTSP stream ended"
                ch, pkt = pkt_res
                if ch != rtp_channel:
                    continue
                for au, is_key, ts_ms in depack.feed_rtp(pkt, expected_pt=sdp["pt"]):
                    cur_sig = (depack.codec_string, depack.vps, depack.sps, depack.pps)
                    if cur_sig != last_cfg_sig:
                        last_cfg_sig = cur_sig
                        self._broadcast_config_bytes(_build_config_json(depack), depack.codec)
                    self._broadcast_frame(au, is_key, ts_ms, depack.codec)
            return None
        finally:
            try:
                sock.close()
            except Exception:
                pass

    def _run(self) -> None:
        fails = 0
        try:
            while not self._stop.is_set():
                with self._lock:
                    if not self._subs:
                        break
                err: str | None = None
                for url in self.stream_urls:
                    try:
                        err = self._stream_once(url)
                    except Exception as exc:
                        err = str(exc)
                    if err is None:
                        return
                fails += 1
                self._broadcast_error(err or "RTSP unavailable")
                if fails >= 3:
                    # Wait longer before retrying if stream keeps failing (frontend falls back to JPEG)
                    for _ in range(20):
                        if self._stop.is_set():
                            return
                        with self._lock:
                            if not self._subs:
                                return
                        time.sleep(0.5)
                else:
                    time.sleep(1.2)
        finally:
            if callable(self._on_idle):
                self._on_idle()


class RtspStreamHub:
    """Manages shared RTSP workers across all NVRs and channels."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._workers: dict[tuple[Any, ...], _RtspChannelWorker] = {}

    def subscribe(
        self,
        nvr: dict[str, Any],
        channel: int,
        stream: str,
        cam_idx: int,
        out_q: queue.Queue[tuple[int, int, int, int, bytes]],
    ) -> tuple[_RtspChannelWorker, _Subscriber]:
        host = str(nvr.get("host") or "").strip()
        rtsp_port = int(nvr.get("rtsp_port") or 554)
        username = str(nvr.get("username") or "admin").strip()
        password = str(nvr.get("password") or "")
        ov = (nvr.get("channel_overrides") or {}).get(str(channel)) or {}
        custom_rtsp = str(ov.get("rtsp_url") or "").strip()

        urls: list[str] = []
        if custom_rtsp:
            parsed = urllib.parse.urlparse(custom_rtsp)
            if parsed.hostname:
                host = parsed.hostname
                rtsp_port = int(parsed.port or 554)
                if parsed.username:
                    username = urllib.parse.unquote(parsed.username)
                if parsed.password is not None:
                    password = urllib.parse.unquote(parsed.password)
                clean_url = f"rtsp://{host}:{rtsp_port}{parsed.path or '/'}"
                if parsed.query:
                    clean_url += f"?{parsed.query}"
                urls.append(clean_url)
        else:
            primary = channel * 100 + (2 if stream == "sub" else 1)
            secondary = channel * 100 + (1 if stream == "sub" else 2)
            urls.append(f"rtsp://{host}:{rtsp_port}/Streaming/Channels/{primary}")
            urls.append(f"rtsp://{host}:{rtsp_port}/Streaming/Channels/{secondary}")

        key = (host, rtsp_port, username, tuple(urls))
        with self._lock:
            worker = self._workers.get(key)
            if worker is None or (worker._started and not worker._thread.is_alive()):
                def _cleanup(k: tuple[Any, ...] = key) -> None:
                    with self._lock:
                        cur = self._workers.get(k)
                        if cur is worker:
                            self._workers.pop(k, None)

                worker = _RtspChannelWorker(host, rtsp_port, username, password, urls, on_idle=_cleanup)
                self._workers[key] = worker
            sub = worker.subscribe(cam_idx, out_q)
            return worker, sub


GLOBAL_RTSP_HUB = RtspStreamHub()


def shift_playback_path_starttime(playback_path: str, offset_sec: int) -> str:
    """Shift starttime=... inside a Hikvision /Streaming/tracks/... playback path by +offset_sec seconds."""
    import datetime as dt

    clean = (playback_path or "").strip()
    if offset_sec <= 0 or not clean.startswith("/Streaming/tracks/") or "?" not in clean:
        return clean

    m_st = re.search(r"([?&]starttime=)([0-9T:\-]+Z?)", clean, flags=re.IGNORECASE)
    if not m_st:
        return clean
    raw_st = m_st.group(2)
    compact = "-" not in raw_st
    digits_st = re.sub(r"[^0-9]", "", raw_st)
    if len(digits_st) < 14:
        return clean
    try:
        st_dt = dt.datetime.strptime(digits_st[:14], "%Y%m%d%H%M%S")
    except ValueError:
        return clean

    new_st = st_dt + dt.timedelta(seconds=int(offset_sec))
    m_en = re.search(r"[?&]endtime=([0-9T:\-]+Z?)", clean, flags=re.IGNORECASE)
    if m_en:
        digits_en = re.sub(r"[^0-9]", "", m_en.group(1))
        if len(digits_en) >= 14:
            try:
                en_dt = dt.datetime.strptime(digits_en[:14], "%Y%m%d%H%M%S")
                if new_st >= en_dt - dt.timedelta(seconds=2):
                    new_st = max(st_dt, en_dt - dt.timedelta(seconds=2))
            except ValueError:
                pass

    suffix_z = "Z" if raw_st.upper().endswith("Z") else ""
    fmt = "%Y%m%dT%H%M%S" if compact else "%Y-%m-%dT%H:%M:%S"
    new_st_str = new_st.strftime(fmt) + suffix_z
    return clean[: m_st.start(2)] + new_st_str + clean[m_st.end(2) :]


class RtspPlaybackSession:
    """Single-shot RTSP-over-TCP archive playback session with instant abort & TEARDOWN (zero-freeze clip switching)."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._session_hdr: str = ""
        self._rtsp_url: str = ""
        self._cseq: int = 10

    def abort(self) -> None:
        """Immediately unblock any waiting socket read and release the NVR RTSP slot."""
        self.stop_event.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            sess = self._session_hdr
            url = self._rtsp_url
            cseq = self._cseq
        if sock is not None:
            if sess and url:
                try:
                    sock.settimeout(0.35)
                    td = f"TEARDOWN {url} RTSP/1.0\r\nCSeq: {cseq}\r\nSession: {sess}\r\nUser-Agent: HikAgent/3.4\r\n\r\n"
                    sock.sendall(td.encode("utf-8"))
                except Exception:
                    pass
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    @staticmethod
    def _rtsp_req(
        sock: socket.socket,
        reader: _BufferedSocketReader,
        cseq: int,
        method: str,
        url: str,
        username: str,
        password: str,
        extra_headers: dict[str, str] | None = None,
        auth_challenge: str = "",
    ) -> tuple[int, dict[str, str], list[str], bytes, str]:
        hdrs = {"CSeq": str(cseq), "User-Agent": "HikAgent/3.4"}
        if extra_headers:
            hdrs.update(extra_headers)
        if auth_challenge and username:
            hdrs["Authorization"] = _build_rtsp_auth(auth_challenge, method, url, username, password)
        raw = f"{method} {url} RTSP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
        sock.sendall(raw.encode("utf-8"))
        st, rh, www, body = reader.read_rtsp_response()
        if st == 401 and www and username:
            chosen = next((w for w in www if w.lower().startswith("digest ")), www[0])
            cseq += 1
            hdrs["CSeq"] = str(cseq)
            hdrs["Authorization"] = _build_rtsp_auth(chosen, method, url, username, password)
            raw2 = f"{method} {url} RTSP/1.0\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n"
            sock.sendall(raw2.encode("utf-8"))
            st, rh, www, body = reader.read_rtsp_response()
            return st, rh, www, body, chosen
        return st, rh, www, body, auth_challenge

    def stream_to(
        self,
        host: str,
        port: int,
        username: str,
        password: str,
        playback_path: str,
        scale: float,
        write_pkt: Any,
    ) -> None:
        import json

        clean_path = (playback_path or "").strip()
        if not clean_path.startswith("/Streaming/tracks/"):
            write_pkt(MSG_ERROR, 0, 0, b"Invalid playback path")
            return

        rtsp_url = f"rtsp://{host}:{port}{clean_path}"
        sock: socket.socket | None = None
        try:
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.settimeout(5.0)
            with self._lock:
                if self.stop_event.is_set():
                    try:
                        sock.close()
                    except Exception:
                        pass
                    return
                self._sock = sock
                self._rtsp_url = rtsp_url

            reader = _BufferedSocketReader(sock)
            cseq = 1
            auth_ch = ""

            st, rh, _, body, auth_ch = self._rtsp_req(
                sock, reader, cseq, "DESCRIBE", rtsp_url, username, password, {"Accept": "application/sdp"}, auth_ch
            )
            cseq += 2
            if self.stop_event.is_set():
                return
            if st != 200:
                write_pkt(MSG_ERROR, 0, 0, f"RTSP DESCRIBE HTTP {st}".encode("utf-8"))
                return

            content_base = rh.get("content-base") or rtsp_url
            sdp = parse_sdp_video_track(body.decode("utf-8", errors="replace"), content_base)
            track_url = sdp["track_url"]

            st, rh, _, _, auth_ch = self._rtsp_req(
                sock,
                reader,
                cseq,
                "SETUP",
                track_url,
                username,
                password,
                {"Transport": "RTP/AVP/TCP;unicast;interleaved=0-1"},
                auth_ch,
            )
            cseq += 2
            if self.stop_event.is_set():
                return
            if st != 200:
                write_pkt(MSG_ERROR, 0, 0, f"RTSP SETUP HTTP {st}".encode("utf-8"))
                return

            session_hdr = (rh.get("session") or "").split(";", 1)[0].strip()
            with self._lock:
                self._session_hdr = session_hdr
                self._cseq = cseq + 4
            transport = rh.get("transport") or ""
            m_int = re.search(r"interleaved=(\d+)", transport)
            rtp_channel = int(m_int.group(1)) if m_int else 0
            rtcp_channel = rtp_channel + 1

            play_hdrs: dict[str, str] = {"Range": "npt=0.000-"}
            if session_hdr:
                play_hdrs["Session"] = session_hdr
            clamped_scale = max(0.5, min(float(scale or 1.0), 8.0))
            if abs(clamped_scale - 1.0) > 0.05:
                play_hdrs["Scale"] = f"{clamped_scale:.1f}"

            st, _, _, _, auth_ch = self._rtsp_req(
                sock, reader, cseq, "PLAY", rtsp_url, username, password, play_hdrs, auth_ch
            )
            cseq += 2
            if st in (400, 451, 501) and "Scale" in play_hdrs:
                play_hdrs.pop("Scale", None)
                st, _, _, _, auth_ch = self._rtsp_req(
                    sock, reader, cseq, "PLAY", rtsp_url, username, password, play_hdrs, auth_ch
                )
                cseq += 2
            if self.stop_event.is_set():
                return
            if st != 200:
                write_pkt(MSG_ERROR, 0, 0, f"RTSP PLAY HTTP {st}".encode("utf-8"))
                return

            depack = RtpVideoDepacketizer(codec=sdp["codec"], vps=sdp["vps"], sps=sdp["sps"], pps=sdp["pps"])
            last_cfg_sig = (depack.codec_string, depack.vps, depack.sps, depack.pps)
            write_pkt(MSG_CONFIG, 0, 0, _build_config_json(depack))

            sock.settimeout(1.0)
            got_any_frame = False
            sent_keyframe = False
            last_frame_mono = time.monotonic()
            last_hb_mono = time.monotonic()
            last_ka_mono = time.monotonic()

            while not self.stop_event.is_set():
                now = time.monotonic()
                if now - last_hb_mono >= 1.0:
                    last_hb_mono = now
                    write_pkt(MSG_HEARTBEAT, 0, 0, b"")
                if session_hdr and now - last_ka_mono > 25.0:
                    last_ka_mono = now
                    try:
                        ka = f"OPTIONS {rtsp_url} RTSP/1.0\r\nCSeq: {cseq}\r\nSession: {session_hdr}\r\nUser-Agent: HikAgent/3.4\r\n\r\n"
                        cseq += 1
                        sock.sendall(ka.encode("utf-8"))
                    except OSError:
                        break
                try:
                    pkt_res = reader.read_interleaved_packet()
                except socket.timeout:
                    idle_s = time.monotonic() - last_frame_mono
                    if (got_any_frame and idle_s > 3.5) or (not got_any_frame and idle_s > 9.0):
                        if got_any_frame:
                            write_pkt(MSG_EOF, 0, 0, b"EOS")
                        else:
                            write_pkt(MSG_ERROR, 0, 0, b"Archive playback timed out")
                        return
                    continue
                except OSError:
                    break

                if pkt_res is None:
                    if got_any_frame:
                        write_pkt(MSG_EOF, 0, 0, b"EOS")
                    return
                ch, pkt = pkt_res
                if ch == rtcp_channel:
                    # RTCP BYE (packet type 203) signals clean end-of-clip on Hikvision NVRs
                    if len(pkt) >= 2 and pkt[1] == 203:
                        write_pkt(MSG_EOF, 0, 0, b"BYE")
                        return
                    continue
                if ch != rtp_channel:
                    continue

                for au, is_key, ts_ms in depack.feed_rtp(pkt, expected_pt=sdp["pt"]):
                    if self.stop_event.is_set():
                        return
                    cur_sig = (depack.codec_string, depack.vps, depack.sps, depack.pps)
                    if cur_sig != last_cfg_sig:
                        last_cfg_sig = cur_sig
                        write_pkt(MSG_CONFIG, 0, 0, _build_config_json(depack))
                    if not sent_keyframe:
                        if not is_key:
                            continue
                        sent_keyframe = True
                    got_any_frame = True
                    last_frame_mono = time.monotonic()
                    flags = (1 if is_key else 0) | (2 if depack.codec == "h265" else 0)
                    write_pkt(MSG_FRAME, flags, ts_ms, au)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            if not self.stop_event.is_set():
                try:
                    write_pkt(MSG_ERROR, 0, 0, str(exc)[:180].encode("utf-8", errors="replace"))
                except Exception:
                    pass
        finally:
            self.abort()


def build_continuous_playback_path(
    channel: int,
    date_str: str,
    start_sec: int,
    end_sec: int = 86399,
    raw_shift_sec: int = 0,
) -> str:
    """Build a continuous Hikvision RTSP playback URI spanning start_sec..end_sec of date_str (in NVR clock space)."""
    import datetime as dt

    d = dt.date.fromisoformat(date_str)
    day0 = dt.datetime(d.year, d.month, d.day, 0, 0, 0)
    s_clamped = max(0, min(86397, int(start_sec)))
    e_clamped = max(s_clamped + 2, min(86399, int(end_sec)))
    st_nvr = day0 + dt.timedelta(seconds=s_clamped - int(raw_shift_sec))
    en_nvr = day0 + dt.timedelta(seconds=e_clamped - int(raw_shift_sec))
    track_id = int(channel) * 100 + 1
    return (
        f"/Streaming/tracks/{track_id}/"
        f"?starttime={st_nvr.strftime('%Y%m%dT%H%M%SZ')}&endtime={en_nvr.strftime('%Y%m%dT%H%M%SZ')}"
    )


class ArchivePlaybackManager:
    """Tracks active archive playback session batch (1 or N grid cameras) and aborts ALL prior sessions on switch."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_batch: list[RtspPlaybackSession] = []

    def start_batch(self, count: int) -> list[RtspPlaybackSession]:
        batch = [RtspPlaybackSession() for _ in range(max(1, int(count)))]
        with self._lock:
            old = self._active_batch
            self._active_batch = batch
        for s in old:
            s.abort()
        return batch

    def start_new(self) -> RtspPlaybackSession:
        return self.start_batch(1)[0]

    def stop_active(self) -> None:
        with self._lock:
            old = self._active_batch
            self._active_batch = []
        for s in old:
            s.abort()

    def release(self, sess: RtspPlaybackSession) -> None:
        with self._lock:
            if sess in self._active_batch:
                self._active_batch.remove(sess)

    def release_batch(self, batch: list[RtspPlaybackSession]) -> None:
        with self._lock:
            for s in batch:
                if s in self._active_batch:
                    self._active_batch.remove(s)


GLOBAL_ARCHIVE_PLAYER = ArchivePlaybackManager()
