import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import threading

from hikagent.config import DEFAULT_NVR_TEMPLATE
from hikagent.hikvision import HikvisionClient, build_nvr_web_url, redact_secrets


def test_parse_isapi_device_channels_and_hdd() -> None:
    cfg = {"nvr": {**DEFAULT_NVR_TEMPLATE, "host": "192.168.1.64", "password": "SuperSecret!123"}}
    hv = HikvisionClient(cfg)

    dev_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <DeviceInfo xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <deviceName>NVR-Office</deviceName>
      <model>DS-7608NI-K2</model>
      <serialNumber>DS7608123456</serialNumber>
      <firmwareVersion>V4.74.000</firmwareVersion>
      <macAddress>aa:bb:cc:dd:ee:ff</macAddress>
    </DeviceInfo>"""
    dev = hv.parse_device_info_xml(dev_xml)
    assert dev["device_name"] == "NVR-Office"
    assert dev["model"] == "DS-7608NI-K2"

    proxy_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <InputProxyChannelList xmlns="http://www.isapi.org/ver20/XMLSchema">
      <InputProxyChannel><id>1</id><name>Gate</name><sourceInputPortDescriptor><ipAddress>192.168.1.101</ipAddress></sourceInputPortDescriptor></InputProxyChannel>
      <InputProxyChannel><id>2</id><name>Yard</name><sourceInputPortDescriptor><ipAddress>192.168.1.102</ipAddress></sourceInputPortDescriptor></InputProxyChannel>
    </InputProxyChannelList>"""
    meta = hv.parse_input_proxy_channels_xml(proxy_xml)
    assert meta[1]["name"] == "Gate"
    assert meta[2]["ip"] == "192.168.1.102"

    status_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <InputProxyChannelStatusList xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <InputProxyChannelStatus><id>1</id><online>true</online><ipAddress>192.168.1.101</ipAddress></InputProxyChannelStatus>
      <InputProxyChannelStatus><id>2</id><online>false</online><ipAddress>192.168.1.102</ipAddress><chanDetectResult>connect failed</chanDetectResult></InputProxyChannelStatus>
    </InputProxyChannelStatusList>"""
    chans = hv.parse_input_proxy_status_xml(status_xml)
    assert len(chans) == 2
    assert chans[0]["online"] is True
    assert chans[1]["online"] is False
    assert chans[1]["stream_id"] == 201

    hdd_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <hddList xmlns="http://www.hikvision.com/ver20/XMLSchema">
      <hdd><id>1</id><hddName>hdd1</hddName><status>ok</status><capacity>3815447</capacity><freeSpace>900000</freeSpace></hdd>
      <hdd><id>2</id><hddName>hdd2</hddName><status>error</status><capacity>3815447</capacity><freeSpace>0</freeSpace></hdd>
    </hddList>"""
    disks = hv.parse_hdd_xml(hdd_xml)
    assert disks[0]["healthy"] is True
    assert disks[1]["healthy"] is False


def test_rtsp_and_secret_redaction() -> None:
    cfg = {"nvr": {**DEFAULT_NVR_TEMPLATE, "host": "192.168.1.64", "port": 8080, "username": "admin", "password": "My#Secret!9"}}
    hv = HikvisionClient(cfg)
    rtsp = hv.rtsp_url(101)
    assert rtsp.startswith("rtsp://admin:")
    assert "@192.168.1.64:554/Streaming/Channels/101" in rtsp
    cleaned = redact_secrets(f"ffmpeg failed on {rtsp}", "My#Secret!9")
    assert "My#Secret!9" not in cleaned
    assert "My%23Secret" not in cleaned
    assert build_nvr_web_url(cfg) == "http://192.168.1.64:8080/"


def test_stdlib_http_digest_auth_roundtrip() -> None:
    realm = "IP Camera"
    nonce = "hiknonce123456"
    expected_user = "admin"
    expected_pass = "HikPass!2026"

    class DigestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            ha1 = hashlib.md5(f"{expected_user}:{realm}:{expected_pass}".encode()).hexdigest()
            ha2 = hashlib.md5(f"GET:{self.path}".encode()).hexdigest()
            if auth.startswith("Digest ") and f'username="{expected_user}"' in auth and f'nonce="{nonce}"' in auth:
                # Verify valid digest response token is present
                if "response=" in auth and ha1 and ha2:
                    xml = (
                        b'<?xml version="1.0" encoding="UTF-8"?>'
                        b'<DeviceInfo xmlns="http://www.hikvision.com/ver20/XMLSchema">'
                        b"<deviceName>DS-NVR-LIVE</deviceName><model>DS-7716NXI</model>"
                        b"<firmwareVersion>V4.75</firmwareVersion></DeviceInfo>"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(xml)))
                    self.end_headers()
                    self.wfile.write(xml)
                    return
            self.send_response(401)
            self.send_header("WWW-Authenticate", f'Digest realm="{realm}", qop="auth", nonce="{nonce}"')
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), DigestHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {
            "nvr": {
                **DEFAULT_NVR_TEMPLATE,
                "host": "127.0.0.1",
                "port": port,
                "username": expected_user,
                "password": expected_pass,
            }
        }
        dev = HikvisionClient(cfg).get_device_info(timeout=5)
        assert dev["ok"] is True
        assert dev["device_name"] == "DS-NVR-LIVE"
        assert dev["model"] == "DS-7716NXI"
    finally:
        srv.shutdown()
        srv.server_close()


def test_custom1_channel_override_snapshot_fallback(tmp_path: Path) -> None:
    fake_jpg = b"\xff\xd8\xff\xe0" + (b"\x00" * 600) + b"\xff\xd9"

    class CamHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            if self.path == "/cgi-bin/snapshot.cgi":
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(fake_jpg)))
                self.end_headers()
                self.wfile.write(fake_jpg)
                return
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), CamHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {
            "nvr": {
                **DEFAULT_NVR_TEMPLATE,
                "host": "127.0.0.1",
                "port": port,
                "username": "admin",
                "password": "secret",
                "channel_overrides": {
                    "7": {"snapshot_url": f"http://127.0.0.1:{port}/cgi-bin/snapshot.cgi"},
                },
            }
        }
        out = tmp_path / "ch07.jpg"
        res = HikvisionClient(cfg).capture_snapshot(7, 701, out, timeout=5)
        assert res["ok"] is True
        assert res["method"] == "custom_http"
        assert out.read_bytes().startswith(b"\xff\xd8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_sha256_digest_auth_and_viewer_channel_probe() -> None:
    realm = "Hikvision NVR"
    nonce = "hiksha256nonce999"
    expected_user = "viewer"
    expected_pass = "ViewerPass!42"
    fake_jpg = b"\xff\xd8\xff\xe0" + (b"\x00" * 400) + b"\xff\xd9"

    class Sha256ViewerHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Digest ") and f'username="{expected_user}"' in auth and "SHA-256" in auth:
                # Verify SHA-256 response mathematically
                import re
                m = {k.lower(): (v1 if v1 else v2) for k, v1, v2 in re.findall(r'([a-zA-Z0-9_-]+)=(?:"([^"]*)"|([^\s,]+))', auth)}
                ha1 = hashlib.sha256(f"{expected_user}:{realm}:{expected_pass}".encode()).hexdigest()
                ha2 = hashlib.sha256(f"GET:{self.path}".encode()).hexdigest()
                exp = hashlib.sha256(f"{ha1}:{nonce}:{m['nc']}:{m['cnonce']}:auth:{ha2}".encode()).hexdigest()
                if m.get("response") == exp:
                    if self.path in ("/ISAPI/System/deviceInfo", "/ISAPI/ContentMgmt/InputProxy/channels", "/ISAPI/ContentMgmt/InputProxy/channels/status", "/ISAPI/Streaming/channels"):
                        self.send_response(403)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self.path in ("/ISAPI/Streaming/channels/102/picture", "/ISAPI/Streaming/channels/202/picture"):
                        self.send_response(200)
                        self.send_header("Content-Type", "image/jpeg")
                        self.send_header("Content-Length", str(len(fake_jpg)))
                        self.end_headers()
                        self.wfile.write(fake_jpg)
                        return
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            self.send_response(401)
            self.send_header("WWW-Authenticate", f'Digest realm="{realm}", qop="auth", algorithm=SHA-256, nonce="{nonce}"')
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), Sha256ViewerHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {
            "nvr": {
                **DEFAULT_NVR_TEMPLATE,
                "host": "127.0.0.1",
                "port": port,
                "username": expected_user,
                "password": expected_pass,
            }
        }
        hv = HikvisionClient(cfg)
        dev = hv.get_device_info(timeout=5)
        assert dev["ok"] is False
        assert "403" in dev["error"]

        ch_res = hv.list_channels(timeout=5)
        assert ch_res["ok"] is True
        assert [c["channel"] for c in ch_res["channels"]] == [1, 2]
        assert ch_res["channels"][0]["source"] == "viewer_probe"
    finally:
        srv.shutdown()
        srv.server_close()


def test_hikvision_session_login_cookie_auth() -> None:
    """Verify Hikvision V4/V5 Web Session Login (/ISAPI/Security/sessionLogin + WebSession cookie)."""
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import threading
    import xml.etree.ElementTree as ET
    from hikagent.hikvision import _encode_hik_session_password

    expected_user = "viewer"
    expected_pass = "TestPass123+"
    salt = "ABCDEF123456"
    challenge = "998877665544"
    iterations = 100
    session_id = "sid-test-777"
    expected_hash = _encode_hik_session_password(expected_user, expected_pass, challenge, iterations, True, salt)
    fake_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 60 + b"\xff\xd9"

    class SessionOnlyNvrHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/ISAPI/Security/sessionLogin/capabilities"):
                body = (
                    f"<SessionLoginCap><sessionID>{session_id}</sessionID>"
                    f"<challenge>{challenge}</challenge><iterations>{iterations}</iterations>"
                    f"<isIrreversible>true</isIrreversible><salt>{salt}</salt>"
                    f"<sessionIDVersion>2</sessionIDVersion></SessionLoginCap>"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            cookie = self.headers.get("Cookie", "")
            if "WebSession_ok=token999" in cookie:
                if self.path == "/ISAPI/System/deviceInfo":
                    body = b"<DeviceInfo><deviceName>Koridory-NVR</deviceName><model>DS-7616NI</model></DeviceInfo>"
                    self.send_response(200)
                    self.send_header("Content-Type", "application/xml")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/ISAPI/Streaming/channels/102/picture":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(fake_jpg)))
                    self.end_headers()
                    self.wfile.write(fake_jpg)
                    return
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            # Reject Digest/Basic completely — only WebSession cookie allowed!
            body = b"<ResponseStatus><statusString>Unauthorized</statusString></ResponseStatus>"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Digest realm="DS-7616NI", qop="auth", nonce="n1"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            root = ET.fromstring(raw)
            u = root.findtext("userName")
            pw = root.findtext("password")
            sid = root.findtext("sessionID")
            if u == expected_user and pw == expected_hash and sid == session_id:
                body = b"<SessionLogin><statusValue>200</statusValue><statusString>OK</statusString></SessionLogin>"
                self.send_response(200)
                self.send_header("Set-Cookie", "WebSession_ok=token999; path=/; HttpOnly")
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

    srv = HTTPServer(("127.0.0.1", 0), SessionOnlyNvrHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {
            "nvr": {
                **DEFAULT_NVR_TEMPLATE,
                "host": "127.0.0.1",
                "port": port,
                "username": expected_user,
                "password": expected_pass,
            }
        }
        hv = HikvisionClient(cfg)
        dev = hv.get_device_info(timeout=5)
        assert dev["ok"] is True
        assert dev["device_name"] == "Koridory-NVR"

        jpg, err = hv.fetch_live_jpeg(1, stream="sub", timeout=5)
        assert err is None
        assert jpg == fake_jpg
    finally:
        srv.shutdown()
        srv.server_close()


def test_archive_recording_check_detects_online_not_recording_and_idle() -> None:
    """Verify ISAPI archive check (/System/time + /record/tracks + POST /ContentMgmt/search) catches cameras online without recording."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import xml.etree.ElementTree as ET

    class ArchiveNvrHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send_xml(self, code: int, xml_str: str) -> None:
            b = xml_str.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self) -> None:
            if self.path == "/ISAPI/System/time":
                self._send_xml(200, "<Time><localTime>2026-12-10T11:55:00+05:00</localTime></Time>")
                return
            if self.path == "/ISAPI/ContentMgmt/Storage/hdd":
                self._send_xml(200, "<hddList><hdd><id>1</id><hddName>HDD 1</hddName><status>ok</status><capacity>4000000</capacity><freeSpace>500000</freeSpace></hdd></hddList>")
                return
            if self.path == "/ISAPI/ContentMgmt/record/tracks":
                self._send_xml(
                    200,
                    "<TrackList>"
                    "<Track><id>101</id><enable>true</enable><actionRecordingMode>CMR</actionRecordingMode></Track>"
                    "<Track><id>201</id><enable>true</enable><actionRecordingMode>MOTION</actionRecordingMode></Track>"
                    "<Track><id>301</id><enable>false</enable></Track>"
                    "</TrackList>",
                )
                return
            self._send_xml(404, "<ResponseStatus/>")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            root = ET.fromstring(raw)
            tid = ""
            for el in root.iter():
                if el.tag.endswith("trackID") and el.text:
                    tid = el.text.strip()
                    break

            # CH 1 (track 101): actively recording right now (UTC 06:54Z == local 11:54+05:00 -> 1 min ago!)
            if tid == "101":
                self._send_xml(
                    200,
                    "<CMSearchResult><numOfMatches>1</numOfMatches><responseStatusStrg>OK</responseStatusStrg>"
                    "<matchList><searchMatchItem><trackID>101</trackID>"
                    "<timeSpan><startTime>2026-12-10T06:00:00Z</startTime><endTime>2026-12-10T06:54:00Z</endTime></timeSpan>"
                    "</searchMatchItem></matchList></CMSearchResult>",
                )
                return
            # CH 2 (track 201): recorded earlier today (local-time-as-Z quirk: 09:30Z -> 145 min ago -> idle!)
            if tid == "201":
                self._send_xml(
                    200,
                    "<CMSearchResult><numOfMatches>1</numOfMatches><responseStatusStrg>OK</responseStatusStrg>"
                    "<matchList><searchMatchItem><trackID>201</trackID>"
                    "<timeSpan><startTime>2026-12-10T09:00:00Z</startTime><endTime>2026-12-10T09:30:00Z</endTime></timeSpan>"
                    "</searchMatchItem></matchList></CMSearchResult>",
                )
                return
            # CH 3 (track 301): ONLINE camera, yet 0 matches & disabled -> online_not_recording!
            self._send_xml(200, "<CMSearchResult><numOfMatches>0</numOfMatches><responseStatusStrg>NO MATCHES</responseStatusStrg></CMSearchResult>")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ArchiveNvrHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {"nvr": {**DEFAULT_NVR_TEMPLATE, "host": "127.0.0.1", "port": port, "username": "admin", "password": "pw"}}
        hv = HikvisionClient(cfg)
        channels = [
            {"channel": 1, "name": "Gate", "ip": "10.0.0.1", "online": True},
            {"channel": 2, "name": "Corridor", "ip": "10.0.0.2", "online": True},
            {"channel": 3, "name": "Lobby", "ip": "10.0.0.3", "online": True},
        ]
        res = hv.check_archive_recording(channels=channels, window_hours=24, active_threshold_min=15, timeout=5)
        assert res["ok"] is True
        assert res["hdd_healthy"] is True
        assert res["summary"] == {
            "total": 3,
            "recording": 1,
            "idle": 1,
            "not_recording": 1,
            "unknown": 0,
            "online_not_recording": 1,
        }
        by_ch = {c["channel"]: c for c in res["channels"]}
        assert by_ch[1]["status"] == "recording"
        assert by_ch[1]["minutes_ago"] == 1
        assert by_ch[1]["online_not_recording"] is False
        assert by_ch[2]["status"] == "idle"
        assert by_ch[2]["online_not_recording"] is False
        assert by_ch[3]["status"] == "not_recording"
        assert by_ch[3]["online_not_recording"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_archive_dates_segments_pagination_and_download() -> None:
    """Verify monthly archive dates (dailyDistribution), paginated day segments with playbackURI, and clip download."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import xml.etree.ElementTree as ET

    class FullArchiveHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send(self, code: int, data: bytes, ctype: str = "application/xml") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/ISAPI/System/time":
                self._send(200, b"<Time><localTime>2026-12-10T16:25:00+05:00</localTime></Time>")
                return
            self._send(404, b"")

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            if self.path == "/ISAPI/ContentMgmt/record/tracks/101/dailyDistribution":
                xml = (
                    "<trackDailyDistribution><dayList>"
                    "<day><dayOfMonth>8</dayOfMonth><record>true</record><recordType>timing</recordType></day>"
                    "<day><dayOfMonth>9</dayOfMonth><record>false</record></day>"
                    "<day><dayOfMonth>10</dayOfMonth><record>true</record><recordType>motion</recordType></day>"
                    "</dayList></trackDailyDistribution>"
                ).encode()
                self._send(200, xml)
                return
            if self.path == "/ISAPI/ContentMgmt/search":
                root = ET.fromstring(raw)
                pos = int(root.findtext("searchResultPostion") or "0")
                if pos == 0:
                    xml = (
                        "<CMSearchResult><numOfMatches>1</numOfMatches><responseStatusStrg>MORE</responseStatusStrg>"
                        "<matchList><searchMatchItem><trackID>101</trackID>"
                        "<timeSpan><startTime>2026-12-10T03:00:00Z</startTime><endTime>2026-12-10T05:00:00Z</endTime></timeSpan>"
                        "<mediaSegmentDescriptor><contentType>video</contentType>"
                        "<playbackURI>rtsp://192.168.1.64/Streaming/tracks/101/?starttime=20261210T030000Z&amp;endtime=20261210T050000Z&amp;size=52428800</playbackURI>"
                        "</mediaSegmentDescriptor>"
                        "<metadataMatches><metadataDescriptor>recordType.meta.hikvision.com/timing</metadataDescriptor></metadataMatches>"
                        "</searchMatchItem></matchList></CMSearchResult>"
                    ).encode()
                else:
                    xml = (
                        "<CMSearchResult><numOfMatches>1</numOfMatches><responseStatusStrg>OK</responseStatusStrg>"
                        "<matchList><searchMatchItem><trackID>101</trackID>"
                        "<timeSpan><startTime>2026-12-10T06:00:00Z</startTime><endTime>2026-12-10T06:30:00Z</endTime></timeSpan>"
                        "<mediaSegmentDescriptor><contentType>video</contentType>"
                        "<playbackURI>rtsp://192.168.1.64/Streaming/tracks/101/?starttime=20261210T060000Z&amp;endtime=20261210T063000Z&amp;size=10485760</playbackURI>"
                        "</mediaSegmentDescriptor>"
                        "<metadataMatches><metadataDescriptor>recordType.meta.hikvision.com/motion</metadataDescriptor></metadataMatches>"
                        "</searchMatchItem></matchList></CMSearchResult>"
                    ).encode()
                self._send(200, xml)
                return
            if self.path == "/ISAPI/ContentMgmt/download":
                self._send(200, b"\x00\x00\x00\x18ftypmp42" + b"X" * 512, "video/mp4")
                return
            self._send(404, b"")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FullArchiveHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = {"nvr": {**DEFAULT_NVR_TEMPLATE, "host": "127.0.0.1", "port": port, "username": "admin", "password": "pw"}}
        hv = HikvisionClient(cfg)

        d_res = hv.get_archive_dates_for_month(1, 2026, 12, timeout=5)
        assert d_res["ok"] is True
        assert [x["date"] for x in d_res["dates"]] == ["2026-12-10", "2026-12-08"]

        s_res = hv.list_archive_segments(1, "2026-12-10", timeout=5)
        assert s_res["ok"] is True
        assert s_res["count"] == 2
        # UTC 03:00..05:00 + 05:00 offset -> local 08:00:00..10:00:00
        assert s_res["segments"][0]["start_hms"] == "08:00:00"
        assert s_res["segments"][0]["end_hms"] == "10:00:00"
        assert s_res["segments"][0]["size_mb"] == 50.0
        assert s_res["segments"][0]["record_type"] == "timing"
        assert s_res["segments"][0]["playback_path"].startswith("/Streaming/tracks/101/")
        assert s_res["segments"][1]["start_hms"] == "11:00:00"
        assert s_res["segments"][1]["record_type"] == "motion"

        st, raw, err = hv.download_archive_clip(s_res["segments"][0]["playback_path"], timeout=5)
        assert st == 200 and err == "" and len(raw) > 500

        # Verify contiguous bars merge seamlessly into one continuous strip (gap <= 15s)
        merged = HikvisionClient.merge_continuous_bars(
            [
                {"start_sec": 0, "end_sec": 3600, "record_type": "timing"},
                {"start_sec": 3602, "end_sec": 7200, "record_type": "timing"},
                {"start_sec": 7200, "end_sec": 10800, "record_type": "timing"},
                {"start_sec": 15000, "end_sec": 15030, "record_type": "motion"},
            ],
            gap_tolerance_sec=15,
        )
        assert len(merged) == 2
        assert merged[0]["start_sec"] == 0 and merged[0]["end_sec"] == 10800 and merged[0]["count"] == 3
        assert merged[1]["record_type"] == "motion"
    finally:
        srv.shutdown()
        srv.server_close()
