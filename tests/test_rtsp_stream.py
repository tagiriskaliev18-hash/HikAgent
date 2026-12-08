"""Unit and end-to-end tests for pure-stdlib RTSP-over-TCP H.264/H.265 streamer and /api/live-mux."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time
import urllib.request
from pathlib import Path

from hikagent.config import DEFAULT_CONFIG, save_config
from hikagent.rtsp_stream import (
    MSG_CONFIG,
    MSG_FRAME,
    RtpVideoDepacketizer,
    START_CODE,
    parse_sdp_video_track,
)
from hikagent.server import create_server


def _rtp_pkt(pt: int, seq: int, ts: int, marker: bool, payload: bytes) -> bytes:
    b0 = 0x80
    b1 = (0x80 if marker else 0x00) | (pt & 0x7F)
    return struct.pack("!BBHII", b0, b1, seq & 0xFFFF, ts & 0xFFFFFFFF, 0x11223344) + payload


def test_sdp_parsing_and_h264_fua_depacketizer() -> None:
    sps = b"\x67\x42\xe0\x1e\x96\x54\x05\x01"
    pps = b"\x68\xce\x3c\x80"
    sprop = f"{base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}"
    sdp = (
        "v=0\r\n"
        "m=video 0 RTP/AVP 96\r\n"
        "a=rtpmap:96 H264/90000\r\n"
        f"a=fmtp:96 packetization-mode=1;sprop-parameter-sets={sprop}\r\n"
        "a=control:trackID=1\r\n"
    )
    parsed = parse_sdp_video_track(sdp, "rtsp://127.0.0.1:554/Streaming/Channels/102")
    assert parsed["pt"] == 96
    assert parsed["codec"] == "h264"
    assert parsed["codec_string"] == "avc1.42e01e"
    assert parsed["track_url"] == "rtsp://127.0.0.1:554/Streaming/Channels/102/trackID=1"
    assert parsed["sps"] == sps
    assert parsed["pps"] == pps

    depack = RtpVideoDepacketizer(codec="h264", sps=sps, pps=pps)
    # Fragment an IDR NAL (type 5, nal_hdr=0x65) across 2 FU-A RTP packets
    idr_body = b"IDR_PAYLOAD_PART_A" + b"IDR_PAYLOAD_PART_B"
    fua_1 = bytes([0x7C, 0x85]) + idr_body[:18]  # start=1, end=0, type=5
    fua_2 = bytes([0x7C, 0x45]) + idr_body[18:]  # start=0, end=1, type=5

    assert depack.feed_rtp(_rtp_pkt(96, 1, 9000, False, fua_1), expected_pt=96) == []
    out = depack.feed_rtp(_rtp_pkt(96, 2, 9000, True, fua_2), expected_pt=96)
    assert len(out) == 1
    au, is_key, ts_ms = out[0]
    assert is_key is True
    assert ts_ms == 0
    # Must automatically prepend SPS + PPS before IDR in Annex-B format
    expected_au = START_CODE + sps + START_CODE + pps + START_CODE + b"\x65" + idr_body
    assert au == expected_au

    # Delta frame (non-IDR type 1)
    out2 = depack.feed_rtp(_rtp_pkt(96, 3, 12600, True, b"\x41DELTA_DATA"), expected_pt=96)
    assert len(out2) == 1
    au2, is_key2, ts_ms2 = out2[0]
    assert is_key2 is False
    assert ts_ms2 == 40  # 3600 / 90000 = 40ms (25 FPS)
    assert au2 == START_CODE + b"\x41DELTA_DATA"


def test_h265_fu_depacketizer() -> None:
    vps = b"\x40\x01\x0c\x01"
    sps = b"\x42\x01\x01\x01" + b"\x00" * 12
    pps = b"\x44\x01\xc1\x72"
    depack = RtpVideoDepacketizer(codec="h265", vps=vps, sps=sps, pps=pps)
    # Fragment an H.265 IDR_W_RADL (type 19 -> header bytes: (19<<1)=0x26, 0x01) via FU (type 49 -> 0x62, 0x01)
    fu1 = bytes([0x62, 0x01, 0x80 | 19]) + b"HEVC_PART1"
    fu2 = bytes([0x62, 0x01, 0x40 | 19]) + b"HEVC_PART2"
    assert depack.feed_rtp(_rtp_pkt(96, 1, 0, False, fu1), expected_pt=96) == []
    out = depack.feed_rtp(_rtp_pkt(96, 2, 0, True, fu2), expected_pt=96)
    assert len(out) == 1
    au, is_key, _ = out[0]
    assert is_key is True
    assert START_CODE + vps in au
    assert START_CODE + sps in au
    assert START_CODE + pps in au
    assert START_CODE + b"\x26\x01HEVC_PART1HEVC_PART2" in au


def test_rtsp_over_tcp_to_live_mux_endpoint(tmp_path: Path) -> None:
    """End-to-end test: Digest RTSP/TCP server -> RtspStreamHub -> HTTP /api/live-mux binary frames."""
    sps = b"\x67\x42\xe0\x1e\x96\x54\x05\x01"
    pps = b"\x68\xce\x3c\x80"
    sprop = f"{base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}"
    realm = "HikRTSP"
    nonce = "abc12345"

    rtsp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rtsp_sock.bind(("127.0.0.1", 0))
    rtsp_sock.listen(4)
    rtsp_port = rtsp_sock.getsockname()[1]
    stop_ev = threading.Event()

    def _serve_rtsp() -> None:
        rtsp_sock.settimeout(0.5)
        while not stop_ev.is_set():
            try:
                conn, _ = rtsp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                conn.settimeout(3.0)
                buf = b""
                while not stop_ev.is_set():
                    while b"\r\n\r\n" not in buf:
                        ch = conn.recv(4096)
                        if not ch:
                            return
                        buf += ch
                    idx = buf.index(b"\r\n\r\n")
                    req_txt = buf[:idx].decode("utf-8", errors="replace")
                    buf = buf[idx + 4 :]
                    lines = req_txt.splitlines()
                    method, uri, _ = lines[0].split(" ", 2)
                    hdrs = {ln.split(":", 1)[0].strip().lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
                    cseq = hdrs.get("cseq", "1")
                    auth = hdrs.get("authorization", "")

                    ha1 = hashlib.md5(f"admin:{realm}:Secret123".encode()).hexdigest()
                    ha2 = hashlib.md5(f"{method}:{uri}".encode()).hexdigest()
                    want = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode()).hexdigest()
                    if want not in auth:
                        resp = f'RTSP/1.0 401 Unauthorized\r\nCSeq: {cseq}\r\nWWW-Authenticate: Digest realm="{realm}", nonce="{nonce}"\r\n\r\n'
                        conn.sendall(resp.encode())
                        continue

                    if method == "DESCRIBE":
                        sdp = (
                            "v=0\r\n"
                            "m=video 0 RTP/AVP 96\r\n"
                            "a=rtpmap:96 H264/90000\r\n"
                            f"a=fmtp:96 packetization-mode=1;sprop-parameter-sets={sprop}\r\n"
                            "a=control:trackID=1\r\n"
                        ).encode()
                        resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Type: application/sdp\r\nContent-Length: {len(sdp)}\r\n\r\n".encode() + sdp
                        conn.sendall(resp)
                    elif method == "SETUP":
                        resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: SESS99;timeout=60\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n"
                        conn.sendall(resp.encode())
                    elif method == "PLAY":
                        resp = f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: SESS99\r\n\r\n"
                        conn.sendall(resp.encode())
                        # Stream 1 keyframe + 2 delta frames over interleaved channel 0
                        for i in range(6):
                            nal = (b"\x65KEYFRAME_" + str(i).encode()) if i % 3 == 0 else (b"\x41DELTA_" + str(i).encode())
                            pkt = _rtp_pkt(96, i + 1, i * 3600, True, nal)
                            conn.sendall(struct.pack("!BBH", 0x24, 0, len(pkt)) + pkt)
                            time.sleep(0.03)
                        return
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    t_rtsp = threading.Thread(target=_serve_rtsp, daemon=True)
    t_rtsp.start()

    cfg_path = tmp_path / "config.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["nvrs"] = [
        {
            "id": "nvr-test",
            "name": "Test NVR",
            "host": "127.0.0.1",
            "port": 80,
            "rtsp_port": rtsp_port,
            "use_https": False,
            "username": "admin",
            "password": "Secret123",
        }
    ]
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snaps")
    save_config(cfg, cfg_path)

    srv = create_server(host="127.0.0.1", port=0, cfg_path=cfg_path)
    http_port = srv.server_address[1]
    t_http = threading.Thread(target=srv.serve_forever, daemon=True)
    t_http.start()

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        got_config = False
        got_key = False
        got_delta = False
        with opener.open(f"http://127.0.0.1:{http_port}/api/live-mux?cams=nvr-test:1&stream=sub", timeout=6) as resp:
            assert resp.status == 200
            for _ in range(25):
                hdr = resp.read(12)
                if len(hdr) < 12:
                    break
                mtype, cam_idx, flags, ts_ms, plen = struct.unpack("!BBHII", hdr)
                payload = resp.read(plen) if plen else b""
                if mtype == MSG_CONFIG and cam_idx == 0:
                    meta = json.loads(payload.decode())
                    assert meta["codec"] == "avc1.42e01e"
                    got_config = True
                elif mtype == MSG_FRAME and cam_idx == 0:
                    if flags & 1:
                        assert START_CODE + sps in payload
                        assert START_CODE + b"\x65KEYFRAME_" in payload
                        got_key = True
                    else:
                        assert START_CODE + b"\x41DELTA_" in payload
                        got_delta = True
                if got_config and got_key and got_delta:
                    break
        assert got_config and got_key and got_delta
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        rtsp_sock.close()
