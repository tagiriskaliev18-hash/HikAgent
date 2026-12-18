import json
import threading
from pathlib import Path

import requests

from hikagent.config import DEFAULT_CONFIG, save_config
from hikagent.server import create_server


def test_server_endpoints_multi_nvr_and_security(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.json"
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["storage"]["snapshots_dir"] = str(tmp_path / "snapshots")
    cfg["nvrs"] = []
    cfg["llm"]["api_key"] = "HiddenApiKey99"
    cfg["llm"]["ollama_url"] = "http://127.0.0.1:1"  # force offline fallback test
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
        assert "Live-камеры" in r_html.text
        assert "Снимки" in r_html.text

        r_font = requests.get(f"{base}/fonts/ibm-plex-sans-cyrillic-400.woff2", timeout=5)
        assert r_font.status_code == 200
        assert len(r_font.content) > 5000

        # Multi-NVR Demo mode: 2 demo NVRs (6 + 4 = 10 cameras)
        r_state = requests.get(f"{base}/api/state", timeout=5)
        assert r_state.status_code == 200
        st = r_state.json()
        assert st["ok"] is True
        assert st["demo_mode"] is True
        assert len(st["nvrs"]) == 2
        assert len(st["run"]["cameras"]) == 10

        # Filter by a single demo NVR
        r_wh = requests.get(f"{base}/api/state?nvr=demo-warehouse", timeout=5)
        assert r_wh.status_code == 200
        assert len(r_wh.json()["run"]["cameras"]) == 4

        # Config never leaks passwords or API keys
        r_cfg = requests.get(f"{base}/api/config", timeout=5)
        assert r_cfg.status_code == 200
        assert "HiddenApiKey99" not in r_cfg.text
        assert r_cfg.json()["config"]["llm"]["api_key"] == "***"

        # Directory traversal blocked
        r_trav = requests.get(f"{base}/snapshots/../../config.json", timeout=5)
        assert r_trav.status_code in (403, 404)

        # Custom app icon
        r_ico = requests.get(f"{base}/icon.ico", timeout=5)
        assert r_ico.status_code == 200
        assert len(r_ico.content) > 500

        # Live frame & MJPEG stream endpoints with explicit nvr_id
        r_lf = requests.get(f"{base}/api/live-frame/demo-office/1?stream=sub", timeout=5)
        assert r_lf.status_code == 200
        assert len(r_lf.content) > 500

        r_live = requests.get(f"{base}/api/live/demo-office/1?stream=sub&fps=5", stream=True, timeout=5)
        assert r_live.status_code == 200
        assert "multipart/x-mixed-replace" in r_live.headers.get("Content-Type", "")
        chunk = next(r_live.iter_content(chunk_size=512))
        assert b"--frame" in chunk
        r_live.close()

        # Offline AI fallback executes real diagnostic tools cleanly without WinError 10061 failure
        r_chat = requests.post(f"{base}/api/chat", json={"message": "Какие камеры проблемные?"}, timeout=10)
        assert r_chat.status_code == 200
        chat_data = r_chat.json()
        assert chat_data["ok"] is True
        assert chat_data["model"] == "direct-tools"
        assert len(chat_data["tool_calls"]) >= 1

        # Archive recording check endpoint (demo mode, before real NVRs are added)
        r_rec = requests.get(f"{base}/api/recording?nvr=all", timeout=5)
        assert r_rec.status_code == 200
        rec_data = r_rec.json()
        assert rec_data["ok"] is True
        assert rec_data["summary"]["total"] == 10
        assert rec_data["summary"]["online_not_recording"] == 1

        # Archive dates, segments & stop endpoints (demo mode)
        r_ad = requests.get(f"{base}/api/archive/dates?nvr=demo-office&channel=1&year=2026&month=12", timeout=5)
        assert r_ad.status_code == 200
        assert r_ad.json()["ok"] is True and len(r_ad.json()["dates"]) >= 1

        r_as = requests.get(f"{base}/api/archive/segments?nvr=demo-office&channel=1&date=2026-12-10", timeout=5)
        assert r_as.status_code == 200
        as_data = r_as.json()
        assert as_data["ok"] is True and as_data["count"] == 6
        assert as_data["segments"][0]["playback_path"].startswith("/Streaming/tracks/101/")
        assert len(as_data["merged_bars"]) <= 4  # contiguous timing slices merged into continuous bars!

        r_gs = requests.get(f"{base}/api/archive/grid-summary?nvr=all&date=2026-12-10", timeout=5)
        assert r_gs.status_code == 200
        gs_data = r_gs.json()
        assert gs_data["ok"] is True and len(gs_data["per_key"]) == 10 and len(gs_data["combined_bars"]) >= 1

        r_stop = requests.post(f"{base}/api/archive/stop", json={}, timeout=5)
        assert r_stop.status_code == 200 and r_stop.json()["ok"] is True

        # Multi-NVR CRUD: add 2 NVRs with different passwords + channel override + delete
        r_add1 = requests.post(
            f"{base}/api/nvrs",
            json={"name": "Офис", "host": "192.168.1.64", "username": "admin", "password": "PassOne111", "test_connection": False},
            timeout=5,
        )
        assert r_add1.status_code == 200
        nvr1_id = r_add1.json()["nvr_id"]

        r_add2 = requests.post(
            f"{base}/api/nvrs",
            json={"name": "Склад", "host": "192.168.1.65", "username": "admin", "password": "PassTwo222", "test_connection": False},
            timeout=5,
        )
        assert r_add2.status_code == 200
        nvr2_id = r_add2.json()["nvr_id"]
        assert nvr1_id != nvr2_id
        assert "PassOne111" not in r_add2.text
        assert "PassTwo222" not in r_add2.text
        assert len(r_add2.json()["config"]["nvrs"]) == 2

        # Save Custom 1 per-camera override on CH 7
        r_ov = requests.post(
            f"{base}/api/channel-override",
            json={
                "nvr_id": nvr1_id,
                "channel": 7,
                "snapshot_url": "http://192.168.1.107/cgi-bin/snapshot.cgi",
                "username": "camuser",
                "password": "CamPassword7",
            },
            timeout=5,
        )
        assert r_ov.status_code == 200
        saved_raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        ov7 = saved_raw["nvrs"][0]["channel_overrides"]["7"]
        assert ov7["snapshot_url"] == "http://192.168.1.107/cgi-bin/snapshot.cgi"

        # Masked config also hides channel override camera password
        r_cfg2 = requests.get(f"{base}/api/config", timeout=5)
        assert "CamPassword7" not in r_cfg2.text

        # Delete second NVR
        r_del = requests.post(f"{base}/api/nvrs/delete", json={"id": nvr2_id}, timeout=5)
        assert r_del.status_code == 200
        assert len(r_del.json()["config"]["nvrs"]) == 1
    finally:
        srv.shutdown()
        srv.server_close()


def test_gemini_503_automatic_model_failover(monkeypatch) -> None:
    """When primary Gemini model returns HTTP 503 high-demand, agent must automatically fail over to fallback Gemini model."""
    from hikagent import agent as agent_mod

    seen_models: list[str] = []

    def fake_http_json(method, url, payload=None, timeout=90.0, extra_headers=None, direct=False):
        m = (payload or {}).get("model", "")
        seen_models.append(m)
        if m == "gemini-3.5-flash-lite":
            return 503, {"error": {"code": 503, "message": "high demand"}}
        return 200, {"choices": [{"message": {"content": "Все камеры в норме."}}]}

    monkeypatch.setattr(agent_mod, "_http_json", fake_http_json)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _: None)

    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    cfg["llm"] = {
        "provider": "openai",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_key": "fake-key",
        "model": "gemini-3.5-flash-lite",
        "temperature": 0.25,
    }
    res = agent_mod.HikvisionAgent(cfg).chat("Как дела с камерами?")
    assert res["ok"] is True
    assert res["reply"] == "Все камеры в норме."
    assert res["model"] == "gemini-3.1-flash-lite"
    assert seen_models == ["gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
