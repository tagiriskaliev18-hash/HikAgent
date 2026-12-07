import io
import json
from pathlib import Path
import random

from PIL import Image, ImageDraw

from hikagent.capture import list_archive_dates, load_run, run_capture, save_live_frame_photo
from hikagent.config import DEFAULT_CONFIG, load_config, mask_config, save_config


def _jpeg_bytes() -> bytes:
    rng = random.Random(7)
    img = Image.new("RGB", (320, 180), (50, 70, 95))
    d = ImageDraw.Draw(img)
    d.rectangle([60, 40, 200, 140], fill=(170, 190, 210))
    for _ in range(250):
        d.point((rng.randint(0, 319), rng.randint(0, 179)), fill=(rng.randint(30, 220), 120, 180))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class _FakeHikvision:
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

    def capture_snapshot(self, channel, stream_id, out_path: Path, timeout=10):
        out_path.write_bytes(_jpeg_bytes())
        return {"ok": True, "method": "isapi", "bytes": out_path.stat().st_size, "error": None}


def test_mask_config_hides_password(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = load_config(cfg_path)
    cfg["nvr"]["host"] = "192.168.1.64"
    cfg["nvr"]["password"] = "TopSecret42"
    save_config(cfg, cfg_path)

    loaded = load_config(cfg_path)
    masked = mask_config(loaded)
    assert masked["nvr"]["password"] == "***"
    assert masked["nvr"]["password_set"] is True
    assert "TopSecret42" not in json.dumps(masked)


def test_run_capture_creates_dated_folder_and_reports(tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["nvr"]["host"] = "192.168.1.64"
    cfg["nvr"]["password"] = "secret"
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snaps")
    cfg["notifications"]["windows_toast"] = False

    rep = run_capture(cfg, slot="morning", notify=False, client=_FakeHikvision())
    assert rep["ok"] is True
    assert rep["summary"] == {"total": 2, "ok": 1, "warning": 0, "offline": 1}

    run_dir = tmp_path / "snaps" / rep["date"] / "morning"
    assert (run_dir / "report.json").exists()
    assert (run_dir / "report.md").exists()
    assert (run_dir / "ch01_Gate.jpg").exists()

    dates = list_archive_dates(tmp_path / "snaps")
    assert len(dates) == 1
    assert dates[0]["date"] == rep["date"]
    assert load_run(tmp_path / "snaps", rep["date"], "morning")["summary"]["ok"] == 1

    live_res = save_live_frame_photo(cfg, 1, _jpeg_bytes())
    assert live_res["ok"] is True
    assert Path(live_res["path"]).exists()
    assert live_res["slot"] == "live"
    assert (run_dir / "ch01_Gate.jpg").exists()
