import io
import json
from pathlib import Path
import random

from PIL import Image, ImageDraw

from hikagent.capture import list_archive_dates, load_run, run_capture, save_live_frame_photo
from hikagent.config import DEFAULT_CONFIG, get_nvrs, load_config, mask_config, save_config


def _jpeg_bytes(seed: int = 7) -> bytes:
    rng = random.Random(seed)
    img = Image.new("RGB", (320, 180), (50 + (seed * 17) % 60, 70, 95))
    d = ImageDraw.Draw(img)
    x0 = 40 + (seed * 23) % 100
    d.rectangle([x0, 40, x0 + 120, 140], fill=(170, 190, 210))
    for _ in range(250):
        d.point((rng.randint(0, 319), rng.randint(0, 179)), fill=(rng.randint(30, 220), 120, 180))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeHikvision:
    def __init__(self) -> None:
        self._seq = 7

    def get_device_info(self, timeout=8):
        return {"ok": True, "device_name": "NVR-Test", "model": "DS-7604NI", "firmware": "V4.0"}

    def get_hdd_status(self, timeout=8):
        return {"ok": True, "disks": [{"id": "1", "name": "HDD 1", "status": "ok", "capacity_mb": 1000, "free_mb": 500, "healthy": True}]}

    def list_channels(self, timeout=8):
        return {
            "ok": True,
            "channels": [
                {"channel": 1, "stream_id": 101, "name": "Gate", "online": True, "ip": "10.0.0.1", "raw_status": "online"},
                {"channel": 2, "stream_id": 201, "name": "Back", "online": False, "ip": "10.0.0.2", "raw_status": "offline"},
            ],
        }

    def capture_snapshot(self, channel, stream_id, out_path: Path, timeout=10, camera_ip=""):
        self._seq += 1
        out_path.write_bytes(_jpeg_bytes(self._seq))
        return {"ok": True, "method": "isapi", "bytes": out_path.stat().st_size, "error": None}


def test_mask_config_hides_multi_nvr_passwords_and_api_key(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = load_config(cfg_path)
    cfg["nvrs"] = [
        {"id": "nvr-office", "name": "Офис", "host": "192.168.1.64", "password": "TopSecret42", "username": "admin"},
        {"id": "nvr-wh", "name": "Склад", "host": "192.168.1.65", "password": "SecondSecret99", "username": "admin"},
    ]
    cfg["llm"]["api_key"] = "sk-super-secret-token"
    save_config(cfg, cfg_path)

    loaded = load_config(cfg_path)
    assert len(get_nvrs(loaded)) == 2
    masked = mask_config(loaded)
    assert masked["nvrs"][0]["password"] == "***"
    assert masked["nvrs"][0]["password_set"] is True
    assert masked["nvrs"][1]["password"] == "***"
    assert masked["nvrs"][1]["password_set"] is True
    assert masked["llm"]["api_key"] == "***"
    assert masked["llm"]["api_key_set"] is True
    dumped = json.dumps(masked)
    assert "TopSecret42" not in dumped
    assert "SecondSecret99" not in dumped
    assert "sk-super-secret-token" not in dumped


def test_legacy_single_nvr_auto_migration(tmp_path: Path) -> None:
    cfg_path = tmp_path / "legacy_config.json"
    cfg_path.write_text(
        json.dumps({"nvr": {"host": "192.168.1.77", "port": 80, "username": "admin", "password": "OldPassword"}}),
        encoding="utf-8",
    )
    loaded = load_config(cfg_path)
    nvrs = get_nvrs(loaded)
    assert len(nvrs) == 1
    assert nvrs[0]["host"] == "192.168.1.77"
    assert nvrs[0]["password"] == "OldPassword"


def test_run_capture_creates_multi_nvr_dated_folder_and_live_photos(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["nvrs"] = [{"id": "office", "name": "Офис", "host": "192.168.1.64", "password": "secret", "username": "admin"}]
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snaps")
    cfg["notifications"]["windows_toast"] = False

    fake = _FakeHikvision()
    rep = run_capture(cfg, slot="morning", notify=False, client=fake)
    assert rep["ok"] is True
    assert rep["nvr_id"] == "office"
    assert rep["slot"] == "morning"
    assert rep["slot_folder"] == "Утро"
    assert rep["summary"] == {"total": 2, "ok": 1, "warning": 0, "offline": 1}

    jpg_dir = tmp_path / "snaps" / rep["date"] / "192.168.1.64" / "Утро"
    meta_dir = tmp_path / "snaps" / rep["date"] / "office" / "morning"
    assert (meta_dir / "report.json").exists()
    assert (meta_dir / "report.md").exists()
    assert (jpg_dir / "ch01_Gate.jpg").exists()

    rep_ev = run_capture(cfg, slot="evening", notify=False, client=fake)
    assert rep_ev["ok"] is True
    assert rep_ev["slot_folder"] == "Вечер"
    assert (tmp_path / "snaps" / rep_ev["date"] / "192.168.1.64" / "Вечер" / "ch01_Gate.jpg").exists()

    dates = list_archive_dates(tmp_path / "snaps")
    assert len(dates) == 1
    assert dates[0]["date"] == rep["date"]
    assert load_run(tmp_path / "snaps", rep["date"], "morning", nvr_id="office")["summary"]["ok"] == 1
    assert load_run(tmp_path / "snaps", rep["date"], "evening", nvr_id="all")["summary"]["ok"] == 1
    assert load_run(tmp_path / "snaps", rep["date"], "Утро", nvr_id="office")["summary"]["ok"] == 1
    assert load_run(tmp_path / "snaps", rep["date"], "Вечер", nvr_id="office")["summary"]["ok"] == 1

    # Passing legacy 'manual' or saving a live frame must NEVER create 'manual' or 'live' folders
    man_res = run_capture(cfg, slot="manual", notify=False, client=fake)
    assert man_res["slot"] in ("morning", "evening")
    assert man_res["slot_folder"] in ("Утро", "Вечер")
    live_res = save_live_frame_photo(cfg, 1, _jpeg_bytes(99), nvr_id="office", camera_name="Gate")
    assert live_res["ok"] is True
    assert Path(live_res["path"]).exists()
    assert live_res["slot"] in ("morning", "evening")
    assert live_res["slot_folder"] in ("Утро", "Вечер")
    slot_dirs = {p.name for p in (tmp_path / "snaps" / rep["date"] / "192.168.1.64").iterdir() if p.is_dir()}
    assert slot_dirs == {"Утро", "Вечер"}


def test_clean_desktop_snapshots_dir_contains_only_jpg_files(tmp_path: Path) -> None:
    """When storage.meta_dir is set, snapshots_dir must contain ONLY .jpg files inside YYYY-MM-DD/<IP>/<Утро|Вечер>."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["nvrs"] = [{"id": "office", "name": "Офис", "host": "192.168.1.64", "password": "secret", "username": "admin"}]
    snaps = tmp_path / "Desktop_Snimki"
    meta = tmp_path / ".meta"
    cfg["storage"]["snapshots_dir"] = str(snaps)
    cfg["storage"]["meta_dir"] = str(meta)
    cfg["notifications"]["windows_toast"] = False

    fake = _FakeHikvision()
    rep_m = run_capture(cfg, slot="morning", notify=False, client=fake)
    rep_e = run_capture(cfg, slot="evening", notify=False, client=fake)
    rep_man = run_capture(cfg, slot="manual", notify=False, client=fake)
    assert rep_m["ok"] is True and rep_e["ok"] is True and rep_man["ok"] is True

    all_snap_files = [p for p in snaps.rglob("*") if p.is_file()]
    assert len(all_snap_files) >= 2
    assert all(p.suffix.lower() == ".jpg" for p in all_snap_files), f"Non-JPG files found in snapshots_dir: {all_snap_files}"

    # NVR folder name inside YYYY-MM-DD must be strictly the NVR IP address
    date_children = [p.name for p in (snaps / rep_m["date"]).iterdir() if p.is_dir()]
    assert date_children == ["192.168.1.64"]

    # Slot folders inside YYYY-MM-DD/<IP> must be strictly 'Утро' and 'Вечер' (no 'manual', no 'live')
    ip_children = sorted(p.name for p in (snaps / rep_m["date"] / "192.168.1.64").iterdir() if p.is_dir())
    assert ip_children == ["Вечер", "Утро"]

    # Reports and archive listing still work seamlessly via meta_dir
    assert (meta / "latest_multi.json").is_file()
    dates = list_archive_dates(meta)
    assert len(dates) == 1
    assert set(dates[0]["slots"].keys()) == {"morning", "evening"}
    assert load_run(meta, rep_m["date"], "morning", nvr_id="office")["summary"]["ok"] == 1
    assert load_run(meta, rep_e["date"], "evening", nvr_id="office")["summary"]["ok"] == 1

    # Verify HTTP server serves Cyrillic 'Утро'/'Вечер' snapshot URLs with HTTP 200
    import threading
    import requests
    from hikagent.server import create_server

    cfg_path = tmp_path / "cfg_cyr.json"
    save_config(cfg, cfg_path)
    srv = create_server(host="127.0.0.1", port=0, cfg_path=cfg_path)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        img_url = rep_m["cameras"][0]["image_url"]
        r = requests.get(f"http://127.0.0.1:{port}{img_url}", timeout=5)
        assert r.status_code == 200
        assert r.headers.get("Content-Type", "").startswith("image/jpeg")
        assert len(r.content) > 500
    finally:
        srv.shutdown()
        srv.server_close()
