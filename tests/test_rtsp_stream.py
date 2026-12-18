"""Unit and end-to-end tests for pure-stdlib RTSP-over-TCP H.264/H.265 streamer and /api/live-mux."""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from hikagent.config import DEFAULT_CONFIG, save_config
from hikagent.rtsp_stream import (
    MSG_CONFIG,
    MSG_EOF,
    MSG_FRAME,
    RtpVideoDepacketizer,
    START_CODE,
    _RtspChannelWorker,
    _Subscriber,
    build_continuous_playback_path,
    h265_codec_string_from_sps,
    parse_sdp_video_track,
    shift_playback_path_starttime,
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


def test_green_frame_prevention_invariants() -> None:
    """Verify HEVC RBSP parsing, canonical SPS/PPS ordering, RTP seq gap discard, and lossless shared-queue behavior."""
    import queue

    # 1. HEVC SPS containing 0x00 0x00 0x03 emulation prevention bytes must decode level_idc=93 (not 0x00)
    # RBSP: [hdr0, hdr1, vps_flags, profile_idc=1, compat(4 bytes: 60 00 00 00), constraint(6 bytes: B0 00 00 00 00 00), level_idc=93]
    hevc_sps_ebsp = bytes([0x42, 0x01, 0x01, 0x01, 0x60, 0x00, 0x00, 0x03, 0x00, 0xB0, 0x00, 0x00, 0x03, 0x00, 0x00, 0x03, 0x00, 93])
    assert h265_codec_string_from_sps(hevc_sps_ebsp) == "hev1.1.6.L93.B0"

    # 2. Keyframe without SPS/PPS must be skipped; once SPS/PPS arrive, output must be strictly SPS -> PPS -> SEI -> IDR
    depack = RtpVideoDepacketizer(codec="h264")
    assert depack.feed_rtp(_rtp_pkt(96, 1, 1000, True, b"\x65ORPHAN_IDR"), expected_pt=96) == []

    sps = b"\x67\x4d\x00\x1f\x96\x54"
    pps = b"\x68\xee\x3c\x80"
    sei = b"\x06\x05\x01\x02"
    idr = b"\x65REAL_IDR"
    assert depack.feed_rtp(_rtp_pkt(96, 2, 2000, False, sei), expected_pt=96) == []
    assert depack.feed_rtp(_rtp_pkt(96, 3, 2000, False, sps), expected_pt=96) == []
    assert depack.feed_rtp(_rtp_pkt(96, 4, 2000, False, pps), expected_pt=96) == []
    out = depack.feed_rtp(_rtp_pkt(96, 5, 2000, True, idr), expected_pt=96)
    assert len(out) == 1
    au, is_key, _ = out[0]
    assert is_key is True
    assert au == START_CODE + sps + START_CODE + pps + START_CODE + sei + START_CODE + idr

    # 3. Missing middle RTP fragment (seq gap inside FU-A) must discard corrupt frame instead of emitting partial bytes
    fua_start = bytes([0x7C, 0x85]) + b"PART1"
    fua_end = bytes([0x7C, 0x45]) + b"PART3"
    assert depack.feed_rtp(_rtp_pkt(96, 10, 5000, False, fua_start), expected_pt=96) == []
    # seq jumps 10 -> 12 (packet 11 lost)
    assert depack.feed_rtp(_rtp_pkt(96, 12, 5000, True, fua_end), expected_pt=96) == []

    # 4. Shared out_q overflow must NEVER evict another camera's frames and MUST reset sub.got_keyframe=False
    shared_q: queue.Queue[tuple[int, int, int, int, bytes]] = queue.Queue(maxsize=1)
    shared_q.put_nowait((MSG_FRAME, 0, 1, 0, b"CAM0_KEYFRAME"))
    worker = _RtspChannelWorker("127.0.0.1", 554, "admin", "pw", ["rtsp://127.0.0.1:554/1"])
    sub1 = _Subscriber(cam_idx=1, out_q=shared_q, got_config=True, got_keyframe=True)
    ok = worker._push_to_sub(sub1, MSG_FRAME, 0, 40, b"CAM1_DELTA")
    assert ok is False
    assert sub1.got_keyframe is False  # forces clean resync on next IDR instead of green P-frame!
    # Camera 0's frame must remain intact in shared_q!
    preserved = shared_q.get_nowait()
    assert preserved[1] == 0 and preserved[4] == b"CAM0_KEYFRAME"


def test_archive_playback_rtsp_and_instant_clip_switch(tmp_path: Path) -> None:
    """Verify starttime shift, /api/archive/play RTSP playback stream, and instant abort when switching clips."""
    # 1. Starttime shifting clamps properly before endtime + continuous playback path shifts UTC+5 cleanly
    p0 = "/Streaming/tracks/101/?starttime=20261210T060000Z&endtime=20261210T061000Z&name=ch01"
    assert "starttime=20261210T060500Z" in shift_playback_path_starttime(p0, 300)
    assert "starttime=20261210T060958Z" in shift_playback_path_starttime(p0, 9999)
    cp = build_continuous_playback_path(2, "2026-12-10", start_sec=10 * 3600, end_sec=86399, raw_shift_sec=5 * 3600)
    assert cp.startswith("/Streaming/tracks/201/?starttime=20261210T050000Z&endtime=20261210T185959Z")

    # 2. End-to-end RTSP Playback -> /api/archive/play (with rapid switch from clip 1 to clip 2)
    sps = b"\x67\x42\xe0\x1e\x96\x54\x05\x01"
    pps = b"\x68\xce\x3c\x80"
    sprop = f"{base64.b64encode(sps).decode()},{base64.b64encode(pps).decode()}"
    rtsp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    rtsp_sock.bind(("127.0.0.1", 0))
    rtsp_sock.listen(6)
    rtsp_port = rtsp_sock.getsockname()[1]
    stop_ev = threading.Event()
    teardowns: list[str] = []

    def _handle_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(3.0)
            buf = b""
            play_uri = ""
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
                if method == "DESCRIBE":
                    play_uri = uri
                    sdp = (
                        "v=0\r\nm=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
                        f"a=fmtp:96 packetization-mode=1;sprop-parameter-sets={sprop}\r\na=control:trackID=1\r\n"
                    ).encode()
                    conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nContent-Length: {len(sdp)}\r\n\r\n".encode() + sdp)
                elif method == "SETUP":
                    conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: PBSESS\r\nTransport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n".encode())
                elif method == "PLAY":
                    conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\nSession: PBSESS\r\n\r\n".encode())
                    if "clip1" in play_uri:
                        # Slow infinite clip 1 — must be aborted immediately when clip 2 starts!
                        for i in range(60):
                            if stop_ev.is_set():
                                return
                            nal = b"\x65CLIP1_" + str(i).encode()
                            pkt = _rtp_pkt(96, i + 1, i * 3600, True, nal)
                            conn.sendall(struct.pack("!BBH", 0x24, 0, len(pkt)) + pkt)
                            time.sleep(0.05)
                    else:
                        # Clip 2 emits 3 frames + RTCP BYE (EOS)
                        for i in range(3):
                            nal = (b"\x65CLIP2_KEY" if i == 0 else b"\x41CLIP2_D" + str(i).encode())
                            pkt = _rtp_pkt(96, i + 1, i * 3600, True, nal)
                            conn.sendall(struct.pack("!BBH", 0x24, 0, len(pkt)) + pkt)
                            time.sleep(0.02)
                        rtcp_bye = bytes([0x81, 203, 0x00, 0x01, 0x11, 0x22, 0x33, 0x44])
                        conn.sendall(struct.pack("!BBH", 0x24, 1, len(rtcp_bye)) + rtcp_bye)
                        return
                elif method == "TEARDOWN":
                    teardowns.append(uri)
                    return
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def _accept_loop() -> None:
        rtsp_sock.settimeout(0.4)
        while not stop_ev.is_set():
            try:
                c, _ = rtsp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=_handle_conn, args=(c,), daemon=True).start()

    threading.Thread(target=_accept_loop, daemon=True).start()

    cfg_path = tmp_path / "cfg_arch.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["nvrs"] = [{"id": "nvr-1", "name": "NVR", "host": "127.0.0.1", "port": 80, "rtsp_port": rtsp_port, "username": "admin", "password": "pw"}]
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snaps")
    save_config(cfg, cfg_path)

    srv = create_server(host="127.0.0.1", port=0, cfg_path=cfg_path)
    http_port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        # Start slow clip 1 in background
        clip1_path = urllib.parse.quote("/Streaming/tracks/101/?starttime=20261210T060000Z&endtime=20261210T070000Z&name=clip1", safe="")
        clip2_path = urllib.parse.quote("/Streaming/tracks/101/?starttime=20261210T070000Z&endtime=20261210T080000Z&name=clip2", safe="")
        r1 = opener.open(f"http://127.0.0.1:{http_port}/api/archive/play?nvr=nvr-1&path={clip1_path}&scale=1", timeout=5)
        # Read first header of clip 1
        assert len(r1.read(12)) == 12

        # Switch immediately to clip 2 WITHOUT closing clip 1 first — server must auto-abort clip 1 without hanging!
        t_switch = time.monotonic()
        got_cfg = False
        got_key = False
        got_eof = False
        with opener.open(f"http://127.0.0.1:{http_port}/api/archive/play?nvr=nvr-1&path={clip2_path}&scale=2", timeout=5) as r2:
            for _ in range(25):
                hdr = r2.read(12)
                if len(hdr) < 12:
                    break
                mtype, _, flags, _, plen = struct.unpack("!BBHII", hdr)
                payload = r2.read(plen) if plen else b""
                if mtype == MSG_CONFIG:
                    meta = json.loads(payload.decode())
                    assert "sps_b64" in meta and "pps_b64" in meta
                    got_cfg = True
                elif mtype == MSG_FRAME and (flags & 1) and b"CLIP2_KEY" in payload:
                    got_key = True
                elif mtype == MSG_EOF:
                    got_eof = True
                    break
        elapsed = time.monotonic() - t_switch
        assert got_cfg and got_key and got_eof
        assert elapsed < 3.0  # instant zero-freeze switch!
        r1.close()

        # 3. Test multi-camera /api/archive/play-mux (2 cameras simultaneously in 1 HTTP connection!)
        seen_cams: set[int] = set()
        with opener.open(f"http://127.0.0.1:{http_port}/api/archive/play-mux?cams=nvr-1:1,nvr-1:2&date=2026-12-10&start_sec=3600&scale=1", timeout=5) as rm:
            for _ in range(40):
                hdr = rm.read(12)
                if len(hdr) < 12:
                    break
                mtype, cidx, flags, _, plen = struct.unpack("!BBHII", hdr)
                payload = rm.read(plen) if plen else b""
                if mtype == MSG_FRAME and (flags & 1):
                    seen_cams.add(cidx)
                if len(seen_cams) == 2:
                    break
        assert seen_cams == {0, 1}
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()
        rtsp_sock.close()
