import json
import threading
from pathlib import Path

import requests

from hikagent.config import DEFAULT_CONFIG, save_config
from hikagent.server import create_server


def test_server_endpoints_and_security(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snapshots")
    cfg["nvr"]["host"] = ""
    cfg["nvr"]["password"] = "HiddenPass99"
    save_config(cfg, cfg_path)

    srv = create_server(host="127.0.0.1", port=0, cfg_path=cfg_path)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        r_html = requests.get(f"{base}/", timeout=5)
        assert r_html.status_code == 200
        assert "Hikvision Monitor" in r_html.text

        r_font = requests.get(f"{base}/fonts/ibm-plex-sans-cyrillic-400.woff2", timeout=5)
        assert r_font.status_code == 200
        assert len(r_font.content) > 5000

        r_state = requests.get(f"{base}/api/state", timeout=5)
        assert r_state.status_code == 200
        st = r_state.json()
        assert st["ok"] is True
        assert st["demo_mode"] is True
        assert len(st["run"]["cameras"]) == 8

        r_cfg = requests.get(f"{base}/api/config", timeout=5)
        assert r_cfg.status_code == 200
        assert "HiddenPass99" not in r_cfg.text
        assert r_cfg.json()["config"]["nvr"]["password"] == "***"

        r_trav = requests.get(f"{base}/snapshots/../../config.json", timeout=5)
        assert r_trav.status_code in (403, 404)

        r_ico = requests.get(f"{base}/icon.ico", timeout=5)
        assert r_ico.status_code == 200
        assert len(r_ico.content) > 500

        r_lf = requests.get(f"{base}/api/live-frame/1?stream=sub", timeout=5)
        assert r_lf.status_code == 200
        assert len(r_lf.content) > 500

        r_live = requests.get(f"{base}/api/live/1?stream=sub&fps=5", stream=True, timeout=5)
        assert r_live.status_code == 200
        assert "multipart/x-mixed-replace" in r_live.headers.get("Content-Type", "")
        chunk = next(r_live.iter_content(chunk_size=512))
        assert b"--frame" in chunk
        r_live.close()
    finally:
        srv.shutdown()
        srv.server_close()
