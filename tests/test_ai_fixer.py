"""Tests for standalone hik_ai_fixer.py: redaction, safe edits, NVR probe & OpenAI/Anthropic tool loops."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import hik_ai_fixer as fixer


def _make_workspace(tmp_path: Path) -> Path:
    (tmp_path / "hikagent").mkdir(parents=True)
    (tmp_path / "hikagent" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    (tmp_path / "config.json").write_text(
        json.dumps(
            {
                "nvrs": [
                    {
                        "id": "nvr-main",
                        "name": "Основной",
                        "host": "127.0.0.1",
                        "port": 80,
                        "rtsp_port": 554,
                        "use_https": False,
                        "username": "viewer",
                        "password": "SuperSecretNvrPass!99",
                    }
                ],
                "llm": {"api_key": "sk-local-secret-xyz"},
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "fixer_config.json").write_text(
        json.dumps({"provider": "deepseek", "api_key": "sk-fixer-cloud-secret-777", "model": "deepseek-chat"}),
        encoding="utf-8",
    )
    return tmp_path


def test_secret_redaction_and_safe_editing(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    tools = fixer.LocalToolExecutor(ws)

    # 1. Reading config.json must mask passwords & api keys
    cfg_out = tools.tool_read_file("config.json")
    assert "SuperSecretNvrPass!99" not in cfg_out
    assert "sk-local-secret-xyz" not in cfg_out
    assert "***REDACTED***" in cfg_out

    # 2. Reading fixer_config.json must be blocked completely
    fcfg_out = json.loads(tools.tool_read_file("fixer_config.json"))
    assert fcfg_out["ok"] is False
    assert "sk-fixer-cloud-secret-777" not in json.dumps(fcfg_out)

    # 3. Direct edit_file on config.json blocked, sample.py creates backup
    blocked = json.loads(tools.tool_edit_file("config.json", "viewer", "admin"))
    assert blocked["ok"] is False

    edited = json.loads(tools.tool_edit_file("hikagent/sample.py", "VALUE = 1", "VALUE = 42"))
    assert edited["ok"] is True
    assert edited["backup"].startswith("_fixer_backups")
    assert (ws / edited["backup"]).is_file()
    assert (ws / "hikagent" / "sample.py").read_text(encoding="utf-8") == "VALUE = 42\n"

    # 4. update_nvr_setting preserves real password on disk when cloud LLM (local_llm=False)
    upd = json.loads(tools.tool_update_nvr_setting("nvr-main", {"port": 8080, "password": "HACKED"}))
    assert upd["ok"] is True
    assert upd["changed"] == ["port"]
    disk_cfg = json.loads((ws / "config.json").read_text(encoding="utf-8"))
    assert disk_cfg["nvrs"][0]["port"] == 8080
    assert disk_cfg["nvrs"][0]["password"] == "SuperSecretNvrPass!99"

    # 5. upsert_nvr blocks password write on cloud LLM, allows full setup on 100% local LLM
    cloud_block = json.loads(tools.tool_upsert_nvr(name="Коридоры", host="192.168.1.99", username="viewer", password="LocalOnlyPass"))
    assert cloud_block["ok"] is False

    local_tools = fixer.LocalToolExecutor(ws, local_llm=True)
    local_ok = json.loads(local_tools.tool_upsert_nvr(name="Коридоры", host="192.168.1.99", username="viewer", password="LocalOnlyPass"))
    assert local_ok["ok"] is True
    assert local_ok["password_saved"] is True
    disk_cfg2 = json.loads((ws / "config.json").read_text(encoding="utf-8"))
    assert len(disk_cfg2["nvrs"]) == 2
    assert disk_cfg2["nvrs"][1]["password"] == "LocalOnlyPass"


def test_probe_nvr_auth_reports_session_login_without_leaking_password(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)

    class MockNvrHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_GET(self) -> None:
            if self.path.startswith("/ISAPI/Security/sessionLogin/capabilities"):
                body = (
                    b"<SessionLoginCap><sessionID>abc123</sessionID>"
                    b"<challenge>deadbeef</challenge><iterations>100</iterations>"
                    b"<isIrreversible>true</isIrreversible><salt>SALT99</salt></SessionLoginCap>"
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = b"<ResponseStatus><statusString>Unauthorized</statusString><subStatusCode>badAuthorization</subStatusCode></ResponseStatus>"
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Digest qop="auth", realm="DS-7732NI", nonce="1234", algorithm=SHA-256')
            self.send_header("Content-Type", "application/xml")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = HTTPServer(("127.0.0.1", 0), MockNvrHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        cfg = json.loads((ws / "config.json").read_text(encoding="utf-8"))
        cfg["nvrs"][0]["port"] = port
        cfg["nvrs"][0]["rtsp_port"] = 1
        (ws / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

        tools = fixer.LocalToolExecutor(ws)
        raw = tools.tool_probe_nvr_auth("nvr-main")
        assert "SuperSecretNvrPass!99" not in raw
        parsed = json.loads(raw)
        assert parsed["session_login_capabilities"]["status"] == 200
        assert parsed["session_login_capabilities"]["xml"]["sessionID"] == "abc123"
        assert parsed["session_login_capabilities"]["xml"]["iterations"] == "100"
        assert any("SHA-256" in h for h in parsed["unauth_challenge"]["www_authenticate"])
    finally:
        srv.shutdown()
        srv.server_close()


def test_openai_and_anthropic_tool_call_roundtrips(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    tools = fixer.LocalToolExecutor(ws)
    turn_counter = {"oai": 0, "ant": 0, "ol": 0}

    class MockLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            req_body = json.loads(self.rfile.read(n).decode("utf-8"))

            if self.path.endswith("/chat/completions"):
                turn_counter["oai"] += 1
                if turn_counter["oai"] == 1:
                    resp = {
                        "choices": [
                            {
                                "message": {
                                    "role": "assistant",
                                    "content": "",
                                    "tool_calls": [
                                        {
                                            "id": "call_1",
                                            "type": "function",
                                            "function": {"name": "read_file", "arguments": '{"path": "config.json"}'},
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                else:
                    # Verify tool output never carried the raw password
                    assert "SuperSecretNvrPass!99" not in json.dumps(req_body)
                    resp = {"choices": [{"message": {"role": "assistant", "content": "OAI_DONE"}}]}
            elif self.path.endswith("/api/chat"):
                turn_counter["ol"] += 1
                assert req_body["options"]["num_ctx"] == 16384
                assert req_body["think"] is False
                if turn_counter["ol"] == 1:
                    resp = {
                        "message": {
                            "role": "assistant",
                            "content": "<think>checking</think>",
                            "tool_calls": [
                                {"function": {"name": "read_file", "arguments": {"path": "hikagent/sample.py"}}}
                            ],
                        }
                    }
                else:
                    resp = {"message": {"role": "assistant", "content": "<think>done</think>OLLAMA_DONE"}}
            else:
                turn_counter["ant"] += 1
                if turn_counter["ant"] == 1:
                    resp = {
                        "content": [
                            {"type": "tool_use", "id": "tu_1", "name": "read_file", "input": {"path": "hikagent/sample.py"}}
                        ]
                    }
                else:
                    resp = {"content": [{"type": "text", "text": "ANT_DONE"}]}

            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = HTTPServer(("127.0.0.1", 0), MockLLMHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        llm_oai = fixer.StdlibLLMClient(
            {"protocol": "openai", "api_base": f"http://127.0.0.1:{port}/v1", "api_key": "test", "model": "deepseek-chat"}
        )
        ans1 = fixer.run_agent_turn(llm_oai, tools, [], "Проверь config", "BANNER", max_steps=4)
        assert ans1 == "OAI_DONE"

        llm_ant = fixer.StdlibLLMClient(
            {"protocol": "anthropic", "api_base": f"http://127.0.0.1:{port}/v1/messages", "api_key": "test", "model": "claude-sonnet-4-20250514"}
        )
        ans2 = fixer.run_agent_turn(llm_ant, tools, [], "Прочитай sample.py", "BANNER", max_steps=4)
        assert ans2 == "ANT_DONE"

        llm_ol = fixer.StdlibLLMClient(
            {"protocol": "ollama", "api_base": f"http://127.0.0.1:{port}", "model": "qwen3:8b", "num_ctx": 16384, "think": False}
        )
        ans3 = fixer.run_agent_turn(llm_ol, tools, [], "Прочитай sample.py локально", "BANNER", max_steps=4)
        assert ans3 == "OLLAMA_DONE"
    finally:
        srv.shutdown()
        srv.server_close()
