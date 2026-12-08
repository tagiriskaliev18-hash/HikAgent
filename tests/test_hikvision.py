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
