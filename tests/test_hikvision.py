from hikagent.config import DEFAULT_CONFIG
from hikagent.hikvision import HikvisionClient, build_nvr_web_url, redact_secrets


def test_parse_isapi_device_channels_and_hdd() -> None:
    cfg = {"nvr": {**DEFAULT_CONFIG["nvr"], "host": "192.168.1.64", "password": "SuperSecret!123"}}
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
    cfg = {"nvr": {**DEFAULT_CONFIG["nvr"], "host": "192.168.1.64", "port": 8080, "username": "admin", "password": "My#Secret!9"}}
    hv = HikvisionClient(cfg)
    rtsp = hv.rtsp_url(101)
    assert rtsp.startswith("rtsp://admin:")
    assert "@192.168.1.64:554/Streaming/Channels/101" in rtsp
    cleaned = redact_secrets(f"ffmpeg failed on {rtsp}", "My#Secret!9")
    assert "My#Secret!9" not in cleaned
    assert "My%23Secret" not in cleaned
    assert build_nvr_web_url(cfg) == "http://192.168.1.64:8080/"
