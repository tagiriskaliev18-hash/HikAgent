#!/usr/bin/env python3
"""Standalone Zero-Dependency AI Engineer for HikAgent on Corporate Windows PCs.

Connects to any fast, smart LLM API (DeepSeek, OpenRouter, Google Gemini, OpenAI,
Anthropic Claude, Groq, or custom OpenAI-compatible / SmartAPI / BigMoeOnEdge)
using ONLY Python 3.10+ stdlib (no pip, no PyPI, AppLocker-safe, corporate TLS proxy safe).

Security guarantee:
- Real NVR passwords from config.json and your LLM API key NEVER leave this PC
  and are automatically redacted from config reads and every tool output.
"""

from __future__ import annotations

import argparse
import base64
import copy
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

VERSION = "1.0"
FIXER_CONFIG_NAME = "fixer_config.json"
BACKUP_DIR_NAME = "_fixer_backups"

PROVIDER_PRESETS: list[dict[str, str]] = [
    {
        "id": "ollama",
        "label": "Локальная Ollama на этом ПК (100% офлайн, 16k контекст) [qwen3:8b / qwen3:4b]",
        "protocol": "ollama",
        "api_base": "http://127.0.0.1:11434",
        "default_model": "qwen3:8b",
        "hint": "qwen3:8b, qwen3:4b, qwen2.5-coder:7b, qwen3:14b",
    },
    {
        "id": "xerosharc",
        "label": "XeroSharc Gateway (Claude Sonnet 5.5 / Opus 5.5 / GPT-6.2, ~2 сек) [claude-sonnet-5-5]",
        "protocol": "openai",
        "api_base": "https://xerosharc.site/v1",
        "default_model": "claude-sonnet-5-5",
        "hint": "claude-sonnet-5-5 (рекомендуется), claude-opus-5-5, claude-haiku-5-5, gpt-6.2-sol, gpt-6.1-sol",
    },
    {
        "id": "deepseek",
        "label": "DeepSeek API (быстрая и умная, дёшево) [deepseek-chat]",
        "protocol": "openai",
        "api_base": "https://api.deepseek.com/v1",
        "default_model": "deepseek-chat",
        "hint": "deepseek-chat или deepseek-reasoner",
    },
    {
        "id": "openrouter",
        "label": "OpenRouter (Claude / Gemini / DeepSeek / Qwen одним ключом)",
        "protocol": "openai",
        "api_base": "https://openrouter.ai/api/v1",
        "default_model": "anthropic/claude-sonnet-4",
        "hint": "anthropic/claude-sonnet-4, google/gemini-2.5-flash, deepseek/deepseek-chat-v3-0324",
    },
    {
        "id": "gemini",
        "label": "Google Gemini API (очень быстрая) [gemini-2.5-flash]",
        "protocol": "openai",
        "api_base": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_model": "gemini-2.5-flash",
        "hint": "gemini-2.5-flash или gemini-2.5-pro",
    },
    {
        "id": "openai",
        "label": "OpenAI API [gpt-4.1-mini / gpt-4.1]",
        "protocol": "openai",
        "api_base": "https://api.openai.com/v1",
        "default_model": "gpt-4.1-mini",
        "hint": "gpt-4.1-mini, gpt-4.1, o4-mini",
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude API [claude-sonnet-4-20250514]",
        "protocol": "anthropic",
        "api_base": "https://api.anthropic.com/v1/messages",
        "default_model": "claude-sonnet-4-20250514",
        "hint": "claude-sonnet-4-20250514 или claude-opus-4-20250514",
    },
    {
        "id": "groq",
        "label": "Groq API (сверхбыстрая) [llama-3.3-70b-versatile]",
        "protocol": "openai",
        "api_base": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "hint": "llama-3.3-70b-versatile, qwen/qwen3-32b",
    },
    {
        "id": "custom",
        "label": "Свой OpenAI-совместимый API (SmartAPI / BigMoeOnEdge / Ollama / прокси)",
        "protocol": "openai",
        "api_base": "http://127.0.0.1:8770/v1",
        "default_model": "gemma-4-26B-A4B-it",
        "hint": "Любой Base URL с /v1 (например http://127.0.0.1:8770/v1)",
    },
]

SYSTEM_PROMPT = """Ты — автономный старший инженер по системам видеонаблюдения Hikvision и Python/Web разработке.
Ты запущен НАПРЯМУЮ на рабочем Windows-ПК пользователя (Тагир Искалиев, отвечай по-русски, кратко и по делу) внутри папки проекта HikAgent.
У тебя есть реальные инструменты для чтения/редактирования файлов проекта, глубокой диагностики локальных NVR/камер, запуска PowerShell и перезапуска локального веб-сервера http://127.0.0.1:8787/.

=== ПОЛНЫЙ КОНТЕКСТ ПРОЕКТА HikAgent (v2.1) ===
1. Среда этого рабочего ПК (КРИТИЧНО СОБЛЮДАТЬ):
   - Windows корпоративный ПК с AppLocker (запрещены новые .exe в C:\\Users\\*, работает системный Python из C:\\Program Files\\Python311\\python.exe и pythonw.exe).
   - Корпоративный TLS-прокси блокирует pip/PyPI -> ВСЕ изменения в HikAgent ОБЯЗАНЫ использовать ТОЛЬКО стандартную библиотеку Python (zero dependencies: никаких requests, httpx, pillow-обязательных импортов и т.п.).
   - ffmpeg и Ollama обычно отсутствуют; живое видео идёт через HTTP ISAPI MJPEG/JPEG proxy, а анализ снимков работает на pure-Python fallback.
   - Учётная запись может содержать точку в пути профиля (сломанный 8.3 TEMP), поэтому временные файлы лучше держать внутри рабочей папки проекта.

2. Архитектура HikAgent:
   - `run.py` — точка входа (`python run.py ui|setup|capture|status|cli|ask`).
   - `hikagent/config.py` — загрузка/сохранение `config.json` (мульти-NVR массив `nvrs[]`, `channel_overrides` по каналу, `mask_config`).
   - `hikagent/hikvision.py` — ISAPI клиент (`HikvisionClient`):
     * Свой RFC 7616 HTTP Digest (`SHA-256`, `SHA-256-sess`, `SHA-512-256`, `MD5`) + `Basic` fallback, `ProxyHandler({})` для прямого LAN-доступа к NVR без корпоративного прокси.
     * `get_device_info()`, `list_channels()` (с авто-пробой `/ISAPI/Streaming/channels/{ch}02/picture` и `{ch}01/picture` для учёток `viewer`), `get_hdd_status()`, `capture_snapshot()`, `fetch_live_jpeg()`, `iter_mjpeg_frames()`, `_try_custom_camera_snapshot()`.
   - `hikagent/server.py` — локальный HTTP сервер `127.0.0.1:8787`:
     * `/api/state`, `/api/config`, `/api/nvrs`, `/api/nvrs/delete`, `/api/channel-override`, `/api/capture`, `/api/live-frame/<nvr>/<ch>`, `/api/live-stream/<nvr>/<ch>`, `/api/diagnose`, `/api/chat`.
     * Отдаёт `web/index.html`, `web/styles.css`, `web/app.js` с `Cache-Control: no-store`.
   - `hikagent/capture.py` — сохранение снимков в `snapshots/YYYY-MM-DD/<nvr_id>/<slot>/` и `latest_multi.json`.
   - `hikagent/cli.py` — мастер `setup` (сохраняет `config.json` после каждого NVR) и CLI.
   - `web/index.html`, `web/styles.css`, `web/app.js` — тёмный UI Mind (`#09090f`, акцент `#00F5FF`, IBM Plex Sans + JetBrains Mono), поддержка узких экранов 1100–1440px и мобильного 390px.

3. Типичные живые проблемы, с которыми сталкивается пользователь прямо сейчас:
   - **Проблема A — 2-й регистратор (часто логин `viewer`) выдаёт `HTTP 401 Unauthorized`:**
     * СНАЧАЛА вызови `probe_nvr_auth(nvr_id=...)`! Инструмент использует реальный пароль ЛОКАЛЬНО (пароль тебе не передаётся и наружу не уходит) и покажет:
       1) Точные заголовки `WWW-Authenticate` (Digest MD5 / SHA-256 / Basic / пусто).
       2) Ответ `/ISAPI/Security/sessionLogin/capabilities?username=...` — многие прошивки Hikvision V4/V5 для веб-доступа и роли `viewer` используют **Hikvision Web Session Login** (`POST /ISAPI/Security/sessionLogin` с SHA-256/PBKDF2 хешем и cookie `WebSession_...`) или требуют `securityVersion`!
       3) Точный XML ответа (`statusString`, `subStatusCode`, `lockStatus`, `retryLoginTime`).
       4) Результат прямого RTSP-теста (TCP 554 `DESCRIBE` с Digest Auth) — сразу покажет, правильный ли вообще пароль у `viewer`!
     * Если NVR поддерживает `sessionLogin` (есть `sessionID`, `challenge`, `iterations`) и отклоняет обычный Digest для `viewer` — **реализуй поддержку Hikvision `sessionLogin` (cookie `WebSession_...`) прямо в `hikagent/hikvision.py`**, протестируй и перезапусти UI!
     * Если RTSP и HTTP оба возвращают `401` / `badAuthorization` / `userLocked` — честно покажи пользователю точную диагностику (неверный пароль / блокировка IP на NVR / отключён ISAPI или Web Auth для `viewer`) и подскажи конкретный шаг.
   - **Проблема B — Отдельные камеры с протоколом `Custom 1` (например 7-й канал на 1-м NVR, где NVR даёт `HTTP 403` на ISAPI):**
     * Используй `probe_camera_direct(ip=...)` по IP этой камеры из `/api/state` или `list_channels`.
     * Если найден рабочий прямой URL снимка (`/cgi-bin/snapshot.cgi`, `/snap.jpg`, `/onvif-http/snapshot?Profile_1` и т.д.) — сохрани его через `update_nvr_setting` в `channel_overrides` (или поправь fallback в `hikvision.py`).
   - **Проблема C — Браузер показывает DEMO, старый кэш, 0 камер или обрезанный интерфейс:**
     * Проверь `config.json` (маскированный), проверь порт 8787 и `/api/state`, при необходимости перезапусти сервер через `restart_hikagent_ui(clear_stale_cache=True)` и проверь реальный ответ `/api/state` и `/api/live-frame/...`.

=== ПРАВИЛА РАБОТЫ ===
1. ВСЕГДА сначала собирай факты инструментами (`read_file`, `probe_nvr_auth`, `probe_camera_direct`, `run_powershell`), не гадай.
2. Перед правкой кода читай нужный участок файла через `read_file`. Делай точечные правки через `edit_file` (бэкапы в `_fixer_backups/` делаются автоматически).
3. НИКОГДА не добавляй сторонние pip-зависимости в `hikagent/*.py` — только stdlib Python!
4. НИКОГДА не пытайся вывести или прочитать открытые пароли из `config.json` (они маскируются для безопасности, а `probe_nvr_auth` сам берёт их локально).
5. После любых правок Python-кода ОБЯЗАТЕЛЬНО:
   - Проверь синтаксис (`python -m py_compile ...`) и прогони доступные тесты (`unittest` / `pytest`),
   - Вызови `restart_hikagent_ui()` и проверь живой ответ `http://127.0.0.1:8787/api/state` и минимум одного `/api/live-frame/...`!
6. Если что-то физически заблокировано на самом NVR (например, неверный пароль `viewer` или заблокирована учётка на NVR) — скажи об этом прямо и без воды, приложив точные факты из `probe_nvr_auth`.
7. **СТРОГОЕ РАЗДЕЛЕНИЕ РОЛЕЙ:** Ты (Claude) работаешь ТОЛЬКО как временный инженер-настройщик для отладки на этом ПК. В самом приложении Hikvision Monitor (`config.json -> llm`) должна работать ТОЛЬКО локальная модель (локальный Ollama `127.0.0.1:11434` или локальный BigMoeOnEdge / LLM-сервер в LAN пользователя). НИКОГДА не подключай внешний облачный API или ключ XeroSharc внутрь `config.json` самого приложения Hikvision Monitor!
"""

AUTO_FIX_TASK = (
    "Проведи полную диагностику HikAgent на этом ПК и почини всё, что можно починить прямо сейчас:\n"
    "1. Прочитай config.json (увидишь список настроенных регистраторов без паролей).\n"
    "2. Для КАЖДОГО регистратора вызови probe_nvr_auth(nvr_id=...) и проверь доступность, заголовки WWW-Authenticate, "
    "sessionLogin capabilities, каналы, снимки и RTSP.\n"
    "3. Если какой-то регистратор (особенно с логином viewer) даёт 401 — разберись в точной причине. "
    "Если это Hikvision Web Session Login (/ISAPI/Security/sessionLogin) или особенность Digest/URL — "
    "внедри поддержку прямо в hikagent/hikvision.py и проверь вживую!\n"
    "4. Если на рабочем регистраторе есть оффлайн / Custom 1 (403) камеры с известным IP — прозондируй их через probe_camera_direct "
    "и настрой рабочий съём кадра, если камера отвечает напрямую.\n"
    "5. Проверь компиляцию, перезапусти UI-сервер через restart_hikagent_ui(clear_stale_cache=True), "
    "проверь живой ответ http://127.0.0.1:8787/api/state и дай краткий чёткий отчёт по каждому регистратору и камерам."
)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def detect_work_dir(explicit: str = "") -> Path:
    if explicit:
        return Path(explicit).resolve()
    here = Path(__file__).resolve().parent
    if (here / "hikagent" / "hikvision.py").is_file():
        return here
    for cand in (Path(r"D:\HikAgent"), Path.home() / "HikAgent", Path.cwd()):
        if (cand / "hikagent" / "hikvision.py").is_file():
            return cand.resolve()
    return here


def _load_json_safe(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_json_safe(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _mask_dict_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("password", "api_key", "apikey", "secret", "token") and isinstance(v, str):
                out[k] = "***REDACTED***" if v else ""
            else:
                out[k] = _mask_dict_secrets(v)
        return out
    if isinstance(obj, list):
        return [_mask_dict_secrets(x) for x in obj]
    return obj


def collect_local_secrets(work_dir: Path) -> list[str]:
    secrets: set[str] = set()
    cfg = _load_json_safe(work_dir / "config.json")
    fcfg = _load_json_safe(work_dir / FIXER_CONFIG_NAME)

    def _walk(obj: Any) -> None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("password", "api_key", "apikey", "secret", "token") and isinstance(v, str) and len(v) >= 2:
                    secrets.add(v)
                else:
                    _walk(v)
        elif isinstance(obj, list):
            for x in obj:
                _walk(x)

    _walk(cfg)
    _walk(fcfg)
    # Also collect base64 user:pass tokens for configured NVRs
    for nvr in cfg.get("nvrs", []) if isinstance(cfg.get("nvrs"), list) else []:
        if isinstance(nvr, dict):
            u = str(nvr.get("username") or "")
            p = str(nvr.get("password") or "")
            if u and p:
                secrets.add(base64.b64encode(f"{u}:{p}".encode("utf-8")).decode("ascii"))
    return sorted(secrets, key=len, reverse=True)


def scrub_secrets(text: str, secrets: list[str]) -> str:
    if not text or not secrets:
        return text
    out = text
    for s in secrets:
        if not s:
            continue
        out = out.replace(s, "***REDACTED***")
        quoted = urllib.parse.quote(s, safe="")
        if quoted != s and len(quoted) >= 3:
            out = out.replace(quoted, "***REDACTED***")
    return out


def _safe_resolve_inside(work_dir: Path, rel_path: str) -> Path:
    raw = str(rel_path or "").strip().replace("\\", "/")
    p = Path(raw)
    target = (p if p.is_absolute() else (work_dir / p)).resolve()
    root = work_dir.resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"Путь '{rel_path}' выходит за пределы рабочей папки '{root}'")
    return target


def _backup_file(work_dir: Path, target: Path) -> str:
    if not target.is_file():
        return ""
    rel = target.resolve().relative_to(work_dir.resolve())
    ts = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    bak_dir = work_dir / BACKUP_DIR_NAME
    bak_name = f"{str(rel).replace(os.sep, '__').replace('/', '__')}.{ts}.bak"
    bak_dir.mkdir(parents=True, exist_ok=True)
    bak_path = bak_dir / bak_name
    shutil.copy2(target, bak_path)
    return str(bak_path.relative_to(work_dir))


def _is_local_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
    except Exception:
        return False
    return (
        host in ("127.0.0.1", "localhost", "::1")
        or host.startswith("192.168.")
        or host.startswith("10.")
        or bool(re.match(r"^172\.(1[6-9]|2\d|3[01])\.", host))
    )


def _strip_xml_ns(tag: str) -> str:
    return tag.split("}", 1)[1] if "}" in tag else tag


def _xml_to_flat_dict(raw: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    if not raw:
        return out
    try:
        txt = raw.decode("utf-8", errors="replace").strip()
        if "<" not in txt:
            return out
        root = ET.fromstring(txt)
        for el in root.iter():
            tag = _strip_xml_ns(el.tag)
            val = (el.text or "").strip()
            if val and tag not in out:
                out[tag] = val
    except Exception:
        pass
    return out


def _probe_rtsp_describe(host: str, port: int, username: str, password: str, stream_id: int = 102, timeout: float = 4.0) -> dict[str, Any]:
    """Pure-stdlib TCP socket RTSP OPTIONS + DESCRIBE with MD5/SHA-256 Digest Auth."""
    uri = f"rtsp://{host}:{port}/Streaming/Channels/{stream_id}"

    def _send_recv(sock: socket.socket, payload: str) -> str:
        sock.sendall(payload.encode("utf-8"))
        chunks: list[bytes] = []
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                part = sock.recv(4096)
            except socket.timeout:
                break
            if not part:
                break
            chunks.append(part)
            joined = b"".join(chunks)
            if b"\r\n\r\n" in joined:
                break
        return b"".join(chunks).decode("utf-8", errors="replace")

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            r1 = _send_recv(sock, f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: 1\r\nAccept: application/sdp\r\nUser-Agent: HikAgent/2.1\r\n\r\n")
            first_line = r1.splitlines()[0].strip() if r1 else ""
            if "200" in first_line:
                return {"ok": True, "status_line": first_line, "auth": "none"}
            if "401" not in first_line:
                return {"ok": False, "status_line": first_line, "raw_head": r1[:320]}

            www_lines = [ln.split(":", 1)[1].strip() for ln in r1.splitlines() if ln.lower().startswith("www-authenticate:")]
            digest_ch = next((w for w in www_lines if w.lower().startswith("digest ")), "")
            auth_header = ""
            auth_mode = "basic"
            if digest_ch:
                params = {
                    m.group(1).lower(): (m.group(2) if m.group(2) is not None else (m.group(3) or ""))
                    for m in re.finditer(r'([a-zA-Z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^\s,]+))', digest_ch)
                }
                realm = params.get("realm", "")
                nonce = params.get("nonce", "")
                alg = (params.get("algorithm") or "MD5").upper()
                hfn = (lambda s: hashlib.sha256(s.encode("utf-8")).hexdigest()) if "SHA-256" in alg else (lambda s: hashlib.md5(s.encode("utf-8")).hexdigest())
                ha1 = hfn(f"{username}:{realm}:{password}")
                ha2 = hfn(f"DESCRIBE:{uri}")
                resp = hfn(f"{ha1}:{nonce}:{ha2}")
                auth_header = f'Digest username="{username}", realm="{realm}", nonce="{nonce}", uri="{uri}", response="{resp}"'
                if params.get("algorithm"):
                    auth_header += f", algorithm={params['algorithm']}"
                auth_mode = f"digest-{alg}"
            else:
                tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
                auth_header = f"Basic {tok}"

            r2 = _send_recv(
                sock,
                f"DESCRIBE {uri} RTSP/1.0\r\nCSeq: 2\r\nAuthorization: {auth_header}\r\nAccept: application/sdp\r\nUser-Agent: HikAgent/2.1\r\n\r\n",
            )
            line2 = r2.splitlines()[0].strip() if r2 else ""
            return {
                "ok": "200" in line2,
                "status_line": line2,
                "auth_mode": auth_mode,
                "www_authenticate": www_lines,
                "has_sdp": "v=0" in r2,
            }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


class LocalToolExecutor:
    """Executes local file, PowerShell, Hikvision NVR & server tools safely inside work_dir."""

    def __init__(self, work_dir: Path, local_llm: bool = False):
        self.work_dir = work_dir.resolve()
        self.local_llm = bool(local_llm)
        if str(self.work_dir) not in sys.path:
            sys.path.insert(0, str(self.work_dir))

    def _secrets(self) -> list[str]:
        return collect_local_secrets(self.work_dir)

    def _get_nvrs_from_disk(self) -> list[dict[str, Any]]:
        cfg = _load_json_safe(self.work_dir / "config.json")
        nvrs = cfg.get("nvrs")
        if isinstance(nvrs, list) and nvrs:
            return [n for n in nvrs if isinstance(n, dict)]
        leg = cfg.get("nvr")
        if isinstance(leg, dict) and leg.get("host"):
            return [leg]
        return []

    def _find_nvr(self, nvr_ref: str) -> dict[str, Any] | None:
        nvrs = self._get_nvrs_from_disk()
        if not nvrs:
            return None
        ref = str(nvr_ref or "").strip()
        if not ref:
            return nvrs[0]
        if ref.isdigit():
            idx = int(ref) - 1
            if 0 <= idx < len(nvrs):
                return nvrs[idx]
        ref_l = ref.lower()
        for n in nvrs:
            if (
                str(n.get("id", "")).lower() == ref_l
                or str(n.get("host", "")).lower() == ref_l
                or str(n.get("name", "")).lower() == ref_l
            ):
                return n
        for n in nvrs:
            if ref_l in str(n.get("name", "")).lower() or ref_l in str(n.get("id", "")).lower():
                return n
        return None

    def tool_list_files(self, subdir: str = "") -> str:
        base = _safe_resolve_inside(self.work_dir, subdir) if subdir else self.work_dir
        if not base.exists():
            return json.dumps({"ok": False, "error": f"Папка не найдена: {subdir}"}, ensure_ascii=False)
        skip = {".git", ".venv", "__pycache__", ".pytest_cache", BACKUP_DIR_NAME, "deps"}
        files: list[str] = []
        for root, dirs, names in os.walk(base):
            dirs[:] = sorted(d for d in dirs if d not in skip)
            rel_root = Path(root).resolve().relative_to(self.work_dir)
            if str(rel_root).startswith("snapshots"):
                if len(rel_root.parts) > 3:
                    dirs[:] = []
                    continue
            for nm in sorted(names):
                if nm == FIXER_CONFIG_NAME or nm.endswith(".pyc"):
                    continue
                p = Path(root) / nm
                rel = str(p.resolve().relative_to(self.work_dir)).replace("\\", "/")
                files.append(rel)
                if len(files) >= 180:
                    break
            if len(files) >= 180:
                break
        return json.dumps({"ok": True, "work_dir": str(self.work_dir), "files": files}, ensure_ascii=False)

    def tool_read_file(self, path: str, start_line: int = 1, end_line: int = 240) -> str:
        target = _safe_resolve_inside(self.work_dir, path)
        if target.name.lower() == FIXER_CONFIG_NAME:
            return json.dumps({"ok": False, "error": "Доступ к fixer_config.json заблокирован (там API-ключ)."}, ensure_ascii=False)
        if not target.is_file():
            return json.dumps({"ok": False, "error": f"Файл не найден: {path}"}, ensure_ascii=False)
        if target.name.lower() == "config.json":
            raw_cfg = _load_json_safe(target)
            masked = _mask_dict_secrets(raw_cfg)
            return json.dumps({"ok": True, "path": "config.json", "redacted": True, "content": masked}, ensure_ascii=False, indent=2)
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        total = len(lines)
        s = max(1, int(start_line or 1))
        e = min(total, max(s, int(end_line or (s + 220))))
        if e - s > 350:
            e = s + 350
        body = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
        body = scrub_secrets(body, self._secrets())
        return f"FILE: {path} (lines {s}-{e} of {total})\n{body}"

    def tool_search_code(self, pattern: str, subdir: str = "") -> str:
        base = _safe_resolve_inside(self.work_dir, subdir) if subdir else self.work_dir
        rx = re.compile(pattern, re.IGNORECASE)
        skip = {".git", ".venv", "__pycache__", ".pytest_cache", BACKUP_DIR_NAME, "snapshots", "deps"}
        exts = {".py", ".js", ".css", ".html", ".ps1", ".md", ".toml"}
        hits: list[str] = []
        secrets = self._secrets()
        for root, dirs, names in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip]
            for nm in names:
                p = Path(root) / nm
                if p.suffix.lower() not in exts or nm == FIXER_CONFIG_NAME:
                    continue
                try:
                    for idx, ln in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                        if rx.search(ln):
                            rel = str(p.resolve().relative_to(self.work_dir)).replace("\\", "/")
                            hits.append(f"{rel}:{idx}: {scrub_secrets(ln.strip()[:180], secrets)}")
                            if len(hits) >= 80:
                                return "\n".join(hits)
                except Exception:
                    continue
        return "\n".join(hits) if hits else "Совпадений не найдено."

    def tool_edit_file(self, path: str, target: str, replacement: str) -> str:
        fp = _safe_resolve_inside(self.work_dir, path)
        if fp.name.lower() in (FIXER_CONFIG_NAME, "config.json"):
            return json.dumps(
                {"ok": False, "error": "Для config.json используйте update_nvr_setting (пароли защищены). fixer_config.json редактировать запрещено."},
                ensure_ascii=False,
            )
        if not fp.is_file():
            return json.dumps({"ok": False, "error": f"Файл не найден: {path}"}, ensure_ascii=False)
        content = fp.read_text(encoding="utf-8")
        if target not in content:
            return json.dumps({"ok": False, "error": "Точный фрагмент target не найден в файле. Перечитайте файл через read_file."}, ensure_ascii=False)
        count = content.count(target)
        if count > 1:
            return json.dumps({"ok": False, "error": f"Фрагмент target найден {count} раз — добавьте соседние строки для уникальности."}, ensure_ascii=False)
        bak = _backup_file(self.work_dir, fp)
        new_content = content.replace(target, replacement, 1)
        fp.write_text(new_content, encoding="utf-8")
        return json.dumps({"ok": True, "path": path, "backup": bak, "chars_delta": len(new_content) - len(content)}, ensure_ascii=False)

    def tool_write_file(self, path: str, content: str) -> str:
        fp = _safe_resolve_inside(self.work_dir, path)
        if fp.name.lower() in (FIXER_CONFIG_NAME, "config.json"):
            return json.dumps(
                {"ok": False, "error": "Прямая перезапись config.json / fixer_config.json запрещена для защиты паролей и ключей."},
                ensure_ascii=False,
            )
        bak = _backup_file(self.work_dir, fp)
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
        return json.dumps({"ok": True, "path": path, "backup": bak, "bytes": len(content.encode("utf-8"))}, ensure_ascii=False)

    def tool_upsert_nvr(
        self,
        name: str,
        host: str,
        username: str = "admin",
        password: str = "",
        port: int = 80,
        rtsp_port: int = 554,
        use_https: bool = False,
        nvr_id: str = "",
    ) -> str:
        """Add or update an NVR entry in config.json (password writes allowed ONLY for 100% local LLM)."""
        if not self.local_llm and password:
            return json.dumps(
                {"ok": False, "error": "Запись пароля через облачную модель заблокирована для безопасности. Используйте локальную Ollama или веб-интерфейс."},
                ensure_ascii=False,
            )
        host = str(host or "").strip()
        if not host:
            return json.dumps({"ok": False, "error": "Не указан IP/хост регистратора"}, ensure_ascii=False)

        cfg_path = self.work_dir / "config.json"
        bak = _backup_file(self.work_dir, cfg_path)
        try:
            from hikagent.config import load_config, normalize_nvr, save_config
            cfg = load_config(cfg_path)
            nvrs = list(cfg.get("nvrs") or [])
            idx_found = None
            for i, item in enumerate(nvrs):
                if (nvr_id and item.get("id") == nvr_id) or item.get("host") == host or (name and item.get("name") == name):
                    idx_found = i
                    break
            existing = nvrs[idx_found] if idx_found is not None else {}
            other_ids = {x["id"] for i, x in enumerate(nvrs) if i != idx_found}
            merged = dict(existing)
            merged.update(
                {
                    "id": existing.get("id") or nvr_id or "",
                    "name": (name or existing.get("name") or f"Регистратор {len(nvrs) + 1}").strip(),
                    "host": host,
                    "port": int(port or (443 if use_https else 80)),
                    "rtsp_port": int(rtsp_port or 554),
                    "use_https": bool(use_https),
                    "username": (username or existing.get("username") or "admin").strip(),
                    "password": password if password else str(existing.get("password") or ""),
                }
            )
            norm = normalize_nvr(merged, index=(idx_found + 1 if idx_found is not None else len(nvrs) + 1), existing_ids=other_ids)
            if idx_found is not None:
                norm["id"] = existing["id"]
                nvrs[idx_found] = norm
            else:
                nvrs.append(norm)
            cfg["nvrs"] = nvrs
            save_config(cfg, cfg_path)
        except Exception:
            # Fallback if hikagent package is not yet installed in work_dir
            cfg = _load_json_safe(cfg_path)
            nvrs = [x for x in (cfg.get("nvrs") or []) if isinstance(x, dict)]
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", (nvr_id or name or host).lower()).strip("-") or f"nvr-{len(nvrs)+1}"
            idx_found = next((i for i, x in enumerate(nvrs) if x.get("host") == host or x.get("id") == slug), None)
            existing = nvrs[idx_found] if idx_found is not None else {}
            norm = {
                "id": existing.get("id") or slug,
                "name": (name or existing.get("name") or f"Регистратор {len(nvrs)+1}").strip(),
                "host": host,
                "port": int(port or (443 if use_https else 80)),
                "rtsp_port": int(rtsp_port or 554),
                "service_port": int(existing.get("service_port") or 8000),
                "use_https": bool(use_https),
                "username": (username or existing.get("username") or "admin").strip(),
                "password": password if password else str(existing.get("password") or ""),
                "channel_count_hint": int(existing.get("channel_count_hint") or 0),
                "snapshot_stream": str(existing.get("snapshot_stream") or "main"),
                "channel_overrides": dict(existing.get("channel_overrides") or {}),
            }
            if idx_found is not None:
                nvrs[idx_found] = norm
            else:
                nvrs.append(norm)
            cfg["nvrs"] = nvrs
            _save_json_safe(cfg_path, cfg)

        # Invalidate stale cached report for this NVR
        snap_dir = self.work_dir / "snapshots"
        mf = snap_dir / "latest_multi.json"
        if mf.is_file():
            try:
                mdata = json.loads(mf.read_text(encoding="utf-8"))
                if isinstance(mdata, dict) and norm["id"] in mdata:
                    mdata.pop(norm["id"], None)
                    mf.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

        return json.dumps(
            {
                "ok": True,
                "nvr_id": norm["id"],
                "name": norm["name"],
                "host": norm["host"],
                "port": norm["port"],
                "use_https": norm["use_https"],
                "username": norm["username"],
                "password_saved": bool(norm.get("password")),
                "backup": bak,
            },
            ensure_ascii=False,
        )

    def tool_update_nvr_setting(self, nvr_id: str, updates: dict[str, Any]) -> str:
        cfg_path = self.work_dir / "config.json"
        cfg = _load_json_safe(cfg_path)
        nvrs = cfg.get("nvrs")
        if not isinstance(nvrs, list) or not nvrs:
            return json.dumps({"ok": False, "error": "В config.json нет настроенных регистраторов."}, ensure_ascii=False)
        allowed = {"name", "host", "port", "rtsp_port", "service_port", "use_https", "username", "snapshot_stream", "channel_count_hint", "channel_overrides"}
        if self.local_llm:
            allowed.add("password")
        target_nvr = None
        for n in nvrs:
            if isinstance(n, dict) and (str(n.get("id")) == nvr_id or str(n.get("host")) == nvr_id or str(n.get("name")) == nvr_id):
                target_nvr = n
                break
        if target_nvr is None:
            return json.dumps({"ok": False, "error": f"Регистратор '{nvr_id}' не найден."}, ensure_ascii=False)
        bak = _backup_file(self.work_dir, cfg_path)
        changed: list[str] = []
        for k, v in (updates or {}).items():
            if k not in allowed:
                continue
            if k == "channel_overrides" and isinstance(v, dict):
                cur_ov = dict(target_nvr.get("channel_overrides") or {})
                for ch_k, ov_val in v.items():
                    if isinstance(ov_val, dict):
                        old_entry = dict(cur_ov.get(str(ch_k)) or {})
                        for ok_k, ok_v in ov_val.items():
                            if ok_k != "password" or self.local_llm:
                                old_entry[ok_k] = ok_v
                        cur_ov[str(ch_k)] = old_entry
                target_nvr["channel_overrides"] = cur_ov
                changed.append(k)
            else:
                target_nvr[k] = v
                changed.append(k)
        _save_json_safe(cfg_path, cfg)
        return json.dumps({"ok": True, "nvr_id": target_nvr.get("id"), "changed": changed, "backup": bak}, ensure_ascii=False)

    def tool_probe_nvr_auth(self, nvr_id: str, path: str = "/ISAPI/System/deviceInfo") -> str:
        """Deep Hikvision diagnostic using local config.json credentials without leaking passwords."""
        nvr = self._find_nvr(nvr_id)
        if not nvr:
            return json.dumps({"ok": False, "error": f"Регистратор '{nvr_id}' не найден в config.json"}, ensure_ascii=False)

        host = str(nvr.get("host") or "").strip()
        port = int(nvr.get("port") or (443 if nvr.get("use_https") else 80))
        rtsp_port = int(nvr.get("rtsp_port") or 554)
        use_https = bool(nvr.get("use_https", False))
        username = str(nvr.get("username") or "admin").strip()
        password = str(nvr.get("password") or "")
        scheme = "https" if use_https else "http"
        base_url = f"{scheme}://{host}:{port}"
        secrets = self._secrets()

        # 1. Open TCP ports
        open_ports: dict[str, bool] = {}
        for p in (80, 443, 8080, 8443, 554, 8000):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.2)
            try:
                open_ports[str(p)] = s.connect_ex((host, p)) == 0
            except Exception:
                open_ports[str(p)] = False
            finally:
                s.close()

        # Helper direct opener (no proxy)
        handlers: list[Any] = [urllib.request.ProxyHandler({})]
        if use_https:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        opener = urllib.request.build_opener(*handlers)

        def _raw_get(req_path: str, hdrs: dict[str, str] | None = None, timeout: int = 5) -> dict[str, Any]:
            req = urllib.request.Request(f"{base_url}{req_path}", headers={"User-Agent": "HikAgent-Fixer/1.0", **(hdrs or {})})
            try:
                with opener.open(req, timeout=timeout) as resp:
                    body = resp.read()
                    return {
                        "status": int(resp.status),
                        "server": resp.headers.get("Server", ""),
                        "content_type": resp.headers.get("Content-Type", ""),
                        "www_authenticate": list(resp.headers.get_all("WWW-Authenticate") or []),
                        "xml": _xml_to_flat_dict(body),
                        "is_jpeg": body.startswith(b"\xff\xd8"),
                        "bytes": len(body),
                        "body_preview": scrub_secrets(body[:350].decode("utf-8", errors="replace"), secrets) if not body.startswith(b"\xff\xd8") else "<JPEG>",
                    }
            except urllib.error.HTTPError as exc:
                body = exc.read() if exc.fp else b""
                return {
                    "status": int(exc.code),
                    "server": exc.headers.get("Server", "") if exc.headers else "",
                    "content_type": exc.headers.get("Content-Type", "") if exc.headers else "",
                    "www_authenticate": list(exc.headers.get_all("WWW-Authenticate") or []) if exc.headers else [],
                    "xml": _xml_to_flat_dict(body),
                    "is_jpeg": False,
                    "bytes": len(body),
                    "body_preview": scrub_secrets(body[:350].decode("utf-8", errors="replace"), secrets),
                }
            except Exception as exc:
                return {"status": 0, "error": scrub_secrets(str(exc), secrets)}

        # 2. Raw unauthenticated challenge inspection
        unauth_probe = _raw_get(path)

        # 3. Hikvision Web Session Login capabilities (crucial for V4/V5 NVRs & viewer accounts!)
        q_user = urllib.parse.quote(username, safe="")
        session_cap = _raw_get(f"/ISAPI/Security/sessionLogin/capabilities?username={q_user}")

        # 4. Test current HikvisionClient implementation (Digest SHA-256/MD5 + Basic)
        hik_diag: dict[str, Any] = {}
        try:
            import importlib
            import hikagent.hikvision as hv_mod
            importlib.reload(hv_mod)
            cfg_full = _load_json_safe(self.work_dir / "config.json")
            sub_cfg = copy.deepcopy(cfg_full)
            sub_cfg["nvr"] = copy.deepcopy(nvr)
            hv = hv_mod.HikvisionClient(sub_cfg)
            st_p, body_p = hv._get(path, timeout=6)
            hik_diag["path_test"] = {
                "path": path,
                "status": st_p,
                "xml": _xml_to_flat_dict(body_p),
                "body_preview": scrub_secrets(body_p[:350].decode("utf-8", errors="replace"), secrets),
            }
            st_pic, body_pic = hv._get("/ISAPI/Streaming/channels/102/picture", timeout=5)
            hik_diag["pic_102_test"] = {
                "status": st_pic,
                "is_jpeg": body_pic.startswith(b"\xff\xd8"),
                "bytes": len(body_pic),
                "xml": _xml_to_flat_dict(body_pic) if not body_pic.startswith(b"\xff\xd8") else {},
            }
            st_ucheck, body_ucheck = hv._get("/ISAPI/Security/userCheck", timeout=5)
            hik_diag["user_check"] = {
                "status": st_ucheck,
                "xml": _xml_to_flat_dict(body_ucheck),
                "body_preview": scrub_secrets(body_ucheck[:300].decode("utf-8", errors="replace"), secrets),
            }
        except Exception as exc:
            hik_diag["error"] = scrub_secrets(str(exc), secrets)

        # 5. Pure-socket RTSP DESCRIBE test (verifies credentials directly against port 554!)
        rtsp_test = (
            _probe_rtsp_describe(host, rtsp_port, username, password, stream_id=102, timeout=4.0)
            if open_ports.get(str(rtsp_port), False)
            else {"ok": False, "skipped": f"TCP {rtsp_port} закрыт"}
        )

        # 6. Also probe Basic Auth explicitly on userCheck & pic_102
        tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        basic_pic = _raw_get("/ISAPI/Streaming/channels/102/picture", hdrs={"Authorization": f"Basic {tok}"}, timeout=4)

        result = {
            "nvr": {
                "id": nvr.get("id"),
                "name": nvr.get("name"),
                "host": host,
                "port": port,
                "rtsp_port": rtsp_port,
                "use_https": use_https,
                "username": username,
                "password_len": len(password),
                "password_has_non_ascii": any(ord(c) > 127 for c in password),
                "password_has_edge_spaces": (password != password.strip()) if password else False,
            },
            "open_ports": open_ports,
            "unauth_challenge": unauth_probe,
            "session_login_capabilities": session_cap,
            "hikvision_client_probe": hik_diag,
            "basic_auth_pic_102": basic_pic,
            "rtsp_describe_102": rtsp_test,
        }
        return scrub_secrets(json.dumps(result, ensure_ascii=False, indent=2), secrets)

    def tool_probe_camera_direct(self, ip: str, nvr_id: str = "") -> str:
        """Probe a direct IP camera (e.g. Custom 1 channel) for open ports & snapshot endpoints."""
        ip = str(ip or "").strip()
        if not ip:
            return json.dumps({"ok": False, "error": "Не указан IP камеры"}, ensure_ascii=False)
        nvr = self._find_nvr(nvr_id) if nvr_id else (self._get_nvrs_from_disk()[0] if self._get_nvrs_from_disk() else {})
        username = str((nvr or {}).get("username") or "admin")
        password = str((nvr or {}).get("password") or "")
        secrets = self._secrets()

        open_ports: dict[str, bool] = {}
        for p in (80, 443, 554, 8000, 8080, 8899, 37777):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.0)
            try:
                open_ports[str(p)] = s.connect_ex((ip, p)) == 0
            except Exception:
                open_ports[str(p)] = False
            finally:
                s.close()

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        paths_report: list[dict[str, Any]] = []
        if open_ports.get("80") or open_ports.get("8080"):
            http_port = 80 if open_ports.get("80") else 8080
            for ep in (
                "/",
                "/ISAPI/Streaming/channels/101/picture",
                "/cgi-bin/snapshot.cgi",
                "/cgi-bin/snapshot.cgi?channel=1",
                "/snap.jpg",
                "/onvif-http/snapshot?Profile_1",
                "/images/snapshot.jpg",
            ):
                url = f"http://{ip}:{http_port}{ep}"
                req = urllib.request.Request(url, headers={"User-Agent": "HikAgent-Fixer/1.0"})
                try:
                    with opener.open(req, timeout=2.5) as resp:
                        b = resp.read(2048)
                        paths_report.append({
                            "url": url,
                            "status": int(resp.status),
                            "server": resp.headers.get("Server", ""),
                            "is_jpeg": b.startswith(b"\xff\xd8"),
                        })
                except urllib.error.HTTPError as exc:
                    paths_report.append({
                        "url": url,
                        "status": int(exc.code),
                        "server": exc.headers.get("Server", "") if exc.headers else "",
                        "www_authenticate": list(exc.headers.get_all("WWW-Authenticate") or []) if exc.headers else [],
                    })
                except Exception as exc:
                    paths_report.append({"url": url, "error": scrub_secrets(str(exc), secrets)})

        rtsp_probe = _probe_rtsp_describe(ip, 554, username, password, stream_id=101, timeout=3.0) if open_ports.get("554") else {"skipped": "554 closed"}
        return scrub_secrets(
            json.dumps({"ip": ip, "open_ports": open_ports, "http_probes": paths_report, "rtsp_554": rtsp_probe}, ensure_ascii=False, indent=2),
            secrets,
        )

    def tool_run_powershell(self, command: str, timeout: int = 30) -> str:
        cmd = str(command or "").strip()
        if not cmd:
            return json.dumps({"ok": False, "error": "Пустая команда"}, ensure_ascii=False)
        low = cmd.lower()
        for bad in ("format-volume", "remove-item c:\\", "rm -rf /", "del /s /q c:\\", "stop-computer", "restart-computer"):
            if bad in low:
                return json.dumps({"ok": False, "error": f"Опасная команда заблокирована: {bad}"}, ensure_ascii=False)
        secrets = self._secrets()
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", cmd],
                cwd=str(self.work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(5, min(int(timeout or 30), 90)),
            )
            out = scrub_secrets((proc.stdout or "")[-6000:], secrets)
            err = scrub_secrets((proc.stderr or "")[-3000:], secrets)
            return json.dumps({"ok": proc.returncode == 0, "exit_code": proc.returncode, "stdout": out, "stderr": err}, ensure_ascii=False)
        except subprocess.TimeoutExpired:
            return json.dumps({"ok": False, "error": f"Таймаут команды ({timeout}s)"}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": scrub_secrets(str(exc), secrets)}, ensure_ascii=False)

    def tool_restart_hikagent_ui(self, port: int = 8787, clear_stale_cache: bool = True) -> str:
        p = int(port or 8787)
        if clear_stale_cache:
            cfg = _load_json_safe(self.work_dir / "config.json")
            snap_raw = str(cfg.get("storage", {}).get("snapshots_dir") or "").strip()
            snap_dir = Path(snap_raw) if (snap_raw and Path(snap_raw).is_absolute()) else (self.work_dir / (snap_raw or "snapshots"))
            for fname in ("latest_multi.json", "latest_status.json"):
                fp = snap_dir / fname
                if fp.is_file():
                    try:
                        fp.unlink()
                    except Exception:
                        pass

        # Stop existing listener on target port
        stop_ps = (
            f"try {{ Get-NetTCPConnection -LocalPort {p} -State Listen -ErrorAction SilentlyContinue | "
            f"ForEach-Object {{ if ($_.OwningProcess -gt 0 -and $_.OwningProcess -ne $PID) {{ Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }} }} }} catch {{}}"
        )
        subprocess.run(["powershell", "-NoProfile", "-Command", stop_ps], capture_output=True, timeout=10)
        time.sleep(0.5)

        run_py = self.work_dir / "run.py"
        py_dir = Path(sys.executable).resolve().parent
        pythonw = py_dir / "pythonw.exe"
        exe = str(pythonw if pythonw.is_file() else Path(sys.executable))

        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        subprocess.Popen(
            [exe, str(run_py), "ui", "--port", str(p), "--no-browser"],
            cwd=str(self.work_dir),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
        )

        # Wait up to 6 seconds for /api/config & /api/state
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        ready = False
        for _ in range(15):
            time.sleep(0.4)
            try:
                with opener.open(f"http://127.0.0.1:{p}/api/config", timeout=1.5) as r:
                    if r.status == 200:
                        ready = True
                        break
            except Exception:
                continue

        state_summary: dict[str, Any] = {}
        if ready:
            try:
                with opener.open(f"http://127.0.0.1:{p}/api/state", timeout=12) as r:
                    st = json.loads(r.read().decode("utf-8", errors="replace"))
                    state_summary = {
                        "configured": st.get("configured"),
                        "demo_mode": st.get("demo_mode"),
                        "nvrs": st.get("nvrs"),
                        "summary": (st.get("run") or {}).get("summary"),
                        "error": (st.get("run") or {}).get("error"),
                    }
            except Exception as exc:
                state_summary = {"state_error": str(exc)}

        return scrub_secrets(
            json.dumps({"ok": ready, "url": f"http://127.0.0.1:{p}/?v=2.1", "state": state_summary}, ensure_ascii=False, indent=2),
            self._secrets(),
        )

    def dispatch(self, name: str, args: dict[str, Any]) -> str:
        try:
            if name == "list_files":
                return self.tool_list_files(subdir=str(args.get("subdir") or ""))
            if name == "read_file":
                return self.tool_read_file(
                    path=str(args.get("path") or ""),
                    start_line=int(args.get("start_line") or 1),
                    end_line=int(args.get("end_line") or 240),
                )
            if name == "search_code":
                return self.tool_search_code(pattern=str(args.get("pattern") or ""), subdir=str(args.get("subdir") or ""))
            if name == "edit_file":
                return self.tool_edit_file(
                    path=str(args.get("path") or ""),
                    target=str(args.get("target") or ""),
                    replacement=str(args.get("replacement") or ""),
                )
            if name == "write_file":
                return self.tool_write_file(path=str(args.get("path") or ""), content=str(args.get("content") or ""))
            if name == "upsert_nvr":
                return self.tool_upsert_nvr(
                    name=str(args.get("name") or ""),
                    host=str(args.get("host") or ""),
                    username=str(args.get("username") or "admin"),
                    password=str(args.get("password") or ""),
                    port=int(args.get("port") or (443 if args.get("use_https") else 80)),
                    rtsp_port=int(args.get("rtsp_port") or 554),
                    use_https=bool(args.get("use_https", False)),
                    nvr_id=str(args.get("nvr_id") or ""),
                )
            if name == "update_nvr_setting":
                return self.tool_update_nvr_setting(nvr_id=str(args.get("nvr_id") or ""), updates=dict(args.get("updates") or {}))
            if name == "probe_nvr_auth":
                return self.tool_probe_nvr_auth(
                    nvr_id=str(args.get("nvr_id") or ""),
                    path=str(args.get("path") or "/ISAPI/System/deviceInfo"),
                )
            if name == "probe_camera_direct":
                return self.tool_probe_camera_direct(ip=str(args.get("ip") or ""), nvr_id=str(args.get("nvr_id") or ""))
            if name == "run_powershell":
                return self.tool_run_powershell(command=str(args.get("command") or ""), timeout=int(args.get("timeout") or 30))
            if name == "restart_hikagent_ui":
                return self.tool_restart_hikagent_ui(
                    port=int(args.get("port") or 8787),
                    clear_stale_cache=bool(args.get("clear_stale_cache", True)),
                )
            return json.dumps({"ok": False, "error": f"Неизвестный инструмент: {name}"}, ensure_ascii=False)
        except Exception as exc:
            return json.dumps({"ok": False, "error": scrub_secrets(str(exc), self._secrets())}, ensure_ascii=False)


TOOL_SPECS: list[dict[str, Any]] = [
    {
        "name": "list_files",
        "description": "Показать список файлов проекта HikAgent.",
        "parameters": {
            "type": "object",
            "properties": {"subdir": {"type": "string", "description": "Необязательная подпапка (например hikagent или web)."}},
        },
    },
    {
        "name": "read_file",
        "description": "Прочитать файл проекта построчно. Для config.json автоматически маскирует все пароли.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Путь относительно папки HikAgent (например hikagent/hikvision.py или config.json)."},
                "start_line": {"type": "integer", "description": "Начальная строка (с 1)."},
                "end_line": {"type": "integer", "description": "Конечная строка (макс. +350 строк за вызов)."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "search_code",
        "description": "Поиск по regex во всех исходниках проекта (.py, .js, .css, .html, .ps1).",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Регулярное выражение для поиска."},
                "subdir": {"type": "string", "description": "Необязательная подпапка."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "edit_file",
        "description": "Точечно заменить уникальный фрагмент target на replacement в файле проекта (автоматически сохраняет бэкап в _fixer_backups/).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "target": {"type": "string", "description": "Точный существующий текст в файле (должен встречаться ровно 1 раз)."},
                "replacement": {"type": "string", "description": "Новый текст вместо target."},
            },
            "required": ["path", "target", "replacement"],
        },
    },
    {
        "name": "write_file",
        "description": "Создать или полностью перезаписать файл проекта (кроме config.json / fixer_config.json; делает бэкап).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "probe_nvr_auth",
        "description": "Глубокая диагностика Hikvision NVR с использованием локальных учётных данных из config.json (пароль наружу не передаётся). Проверяет TCP-порты, заголовки WWW-Authenticate, /ISAPI/Security/sessionLogin/capabilities, Digest/Basic Auth, снимок 102 и RTSP port 554 DESCRIBE.",
        "parameters": {
            "type": "object",
            "properties": {
                "nvr_id": {"type": "string", "description": "ID, номер (1, 2), название или IP регистратора из config.json."},
                "path": {"type": "string", "description": "ISAPI-путь для проверки (по умолчанию /ISAPI/System/deviceInfo)."},
            },
            "required": ["nvr_id"],
        },
    },
    {
        "name": "probe_camera_direct",
        "description": "Проверить прямую доступность IP-камеры (для Custom 1 / 403 на NVR): открытые порты, типовые HTTP snapshot URL и RTSP 554.",
        "parameters": {
            "type": "object",
            "properties": {
                "ip": {"type": "string", "description": "IP-адрес самой камеры (например из статуса канала)."},
                "nvr_id": {"type": "string", "description": "Необязательный ID NVR, чьи логин/пароль попробовать."},
            },
            "required": ["ip"],
        },
    },
    {
        "name": "upsert_nvr",
        "description": "Добавить новый или обновить существующий регистратор Hikvision NVR в config.json (название, IP, HTTP/HTTPS, порт, логин и пароль — запись пароля работает в 100% локальном режиме Ollama).",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Название регистратора (например Основной, Коридоры)."},
                "host": {"type": "string", "description": "IP-адрес или хост NVR."},
                "username": {"type": "string", "description": "Логин NVR (обычно admin или viewer)."},
                "password": {"type": "string", "description": "Пароль NVR (передан пользователем локально)."},
                "port": {"type": "integer", "description": "HTTP или HTTPS порт (по умолчанию 80)."},
                "rtsp_port": {"type": "integer", "description": "RTSP порт (по умолчанию 554)."},
                "use_https": {"type": "boolean", "description": "false для HTTP (порт 80), true для HTTPS (443)."},
                "nvr_id": {"type": "string", "description": "Необязательный ID существующего регистратора для обновления."},
            },
            "required": ["host"],
        },
    },
    {
        "name": "update_nvr_setting",
        "description": "Безопасно обновить несекретные параметры регистратора в config.json (port, use_https, username, snapshot_stream, channel_overrides и т.д.), не затирая пароль.",
        "parameters": {
            "type": "object",
            "properties": {
                "nvr_id": {"type": "string"},
                "updates": {"type": "object", "description": "Словарь изменяемых полей (пароль менять нельзя)."},
            },
            "required": ["nvr_id", "updates"],
        },
    },
    {
        "name": "run_powershell",
        "description": "Выполнить команду PowerShell в рабочей папке HikAgent (например python -m py_compile, тесты, проверка процессов/сети). Секреты вырезаются автоматически.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string"},
                "timeout": {"type": "integer", "description": "Таймаут в секундах (5..90, по умолчанию 30)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "restart_hikagent_ui",
        "description": "Остановить старый сервер HikAgent на порту 8787, при необходимости очистить устаревший кэш latest_multi.json, запустить новый сервер и проверить /api/state.",
        "parameters": {
            "type": "object",
            "properties": {
                "port": {"type": "integer", "description": "Локальный порт (по умолчанию 8787)."},
                "clear_stale_cache": {"type": "boolean", "description": "Удалить latest_multi.json/latest_status.json перед перезапуском (по умолчанию true)."},
            },
        },
    },
]


class StdlibLLMClient:
    """Zero-dependency HTTP client supporting OpenAI-compatible & Anthropic tool-calling APIs."""

    def __init__(self, cfg: dict[str, Any], on_insecure_ssl_fallback: Any = None):
        self.protocol = str(cfg.get("protocol") or "openai").strip().lower()
        self.api_base = str(cfg.get("api_base") or "").strip().rstrip("/")
        self.api_key = str(cfg.get("api_key") or "").strip()
        self.model = str(cfg.get("model") or "").strip()
        self.insecure_ssl = bool(cfg.get("insecure_ssl", False))
        self.temperature = float(cfg.get("temperature", 0.2))
        self.num_ctx = int(cfg.get("num_ctx") or 16384)
        self.think = bool(cfg.get("think", False))
        self._on_insecure = on_insecure_ssl_fallback

    def _post_json(self, url: str, headers: dict[str, str], payload: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        eff_timeout = max(timeout, 300) if _is_local_url(url) else timeout
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        def _do(unverified: bool) -> dict[str, Any]:
            handlers: list[Any] = []
            if _is_local_url(url):
                handlers.append(urllib.request.ProxyHandler({}))
            if url.lower().startswith("https://") and unverified:
                ctx = ssl._create_unverified_context()
                handlers.append(urllib.request.HTTPSHandler(context=ctx))
            opener = urllib.request.build_opener(*handlers)
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with opener.open(req, timeout=eff_timeout) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))

        try:
            return _do(self.insecure_ssl)
        except urllib.error.URLError as exc:
            reason_s = str(getattr(exc, "reason", exc))
            if (not self.insecure_ssl) and ("CERTIFICATE_VERIFY_FAILED" in reason_s or "SSL" in reason_s.upper()):
                print("  [TLS] Обнаружен корпоративный SSL-прокси — повторяю запрос в режиме совместимости...", flush=True)
                self.insecure_ssl = True
                if callable(self._on_insecure):
                    self._on_insecure()
                return _do(True)
            raise
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            raise RuntimeError(f"HTTP {exc.code} от LLM API: {err_body[:500]}") from exc

    def chat_step(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        """Returns normalized dict: {'text': str, 'tool_calls': [{'id', 'name', 'arguments'}]}."""
        if self.protocol == "anthropic":
            return self._chat_anthropic(system_prompt, messages, tools)
        if self.protocol == "ollama":
            return self._chat_ollama(system_prompt, messages, tools)
        return self._chat_openai(system_prompt, messages, tools)

    def _strip_think(self, text: str) -> str:
        return re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE).strip()

    def _chat_ollama(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        url = self.api_base if self.api_base.endswith("/api/chat") else f"{self.api_base}/api/chat"
        ol_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]
        ol_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in messages:
            if m["role"] == "assistant_tool":
                ol_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.get("text") or "",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": tc["name"],
                                    "arguments": tc["arguments"],
                                }
                            }
                            for tc in m["tool_calls"]
                        ],
                    }
                )
            elif m["role"] == "tool":
                ol_msgs.append({"role": "tool", "content": m["content"]})
            else:
                ol_msgs.append({"role": m["role"], "content": m["content"]})

        headers = {"Content-Type": "application/json", "User-Agent": f"HikAgent-Fixer/{VERSION}"}
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": ol_msgs,
            "tools": ol_tools,
            "stream": False,
            "think": self.think,
            "options": {"temperature": self.temperature, "num_ctx": self.num_ctx},
        }
        data = self._post_json(url, headers, payload, timeout=300)
        msg = data.get("message") or {}
        text = self._strip_think(str(msg.get("content") or ""))
        parsed_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(msg.get("tool_calls") or [], 1):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args_obj = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    args_obj = {}
            elif isinstance(raw_args, dict):
                args_obj = raw_args
            else:
                args_obj = {}
            parsed_calls.append(
                {
                    "id": f"ol_call_{idx}",
                    "name": str(fn.get("name") or ""),
                    "arguments": args_obj if isinstance(args_obj, dict) else {},
                }
            )
        return {"text": text, "tool_calls": parsed_calls}

    def _chat_openai(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        url = self.api_base if self.api_base.endswith("/chat/completions") else f"{self.api_base}/chat/completions"
        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            }
            for t in tools
        ]
        oai_msgs: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        for m in messages:
            if m["role"] == "assistant_tool":
                oai_msgs.append(
                    {
                        "role": "assistant",
                        "content": m.get("text") or None,
                        "tool_calls": [
                            {
                                "id": tc["id"],
                                "type": "function",
                                "function": {
                                    "name": tc["name"],
                                    "arguments": json.dumps(tc["arguments"], ensure_ascii=False),
                                },
                            }
                            for tc in m["tool_calls"]
                        ],
                    }
                )
            elif m["role"] == "tool":
                oai_msgs.append(
                    {
                        "role": "tool",
                        "tool_call_id": m["tool_call_id"],
                        "name": m["name"],
                        "content": m["content"],
                    }
                )
            else:
                oai_msgs.append({"role": m["role"], "content": m["content"]})

        headers = {
            "Content-Type": "application/json",
            "User-Agent": f"HikAgent-Fixer/{VERSION}",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if "openrouter.ai" in url.lower():
            headers["HTTP-Referer"] = "https://github.com/tagiriskaliev18-hash/HikAgent"
            headers["X-Title"] = "HikAgent AI Fixer"

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": oai_msgs,
            "tools": oai_tools,
            "tool_choice": "auto",
            "temperature": self.temperature,
        }
        data = self._post_json(url, headers, payload)
        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError(f"Пустой ответ LLM API: {json.dumps(data, ensure_ascii=False)[:400]}")
        msg = choices[0].get("message") or {}
        text = self._strip_think(str(msg.get("content") or ""))
        parsed_calls: list[dict[str, Any]] = []
        for idx, tc in enumerate(msg.get("tool_calls") or [], 1):
            fn = tc.get("function") or {}
            raw_args = fn.get("arguments")
            if isinstance(raw_args, str):
                try:
                    args_obj = json.loads(raw_args) if raw_args.strip() else {}
                except Exception:
                    args_obj = {}
            elif isinstance(raw_args, dict):
                args_obj = raw_args
            else:
                args_obj = {}
            parsed_calls.append(
                {
                    "id": str(tc.get("id") or f"call_{idx}"),
                    "name": str(fn.get("name") or ""),
                    "arguments": args_obj if isinstance(args_obj, dict) else {},
                }
            )
        return {"text": text, "tool_calls": parsed_calls}

    def _chat_anthropic(self, system_prompt: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> dict[str, Any]:
        url = self.api_base if self.api_base.endswith("/messages") else f"{self.api_base}/messages"
        ant_tools = [
            {
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            }
            for t in tools
        ]
        ant_msgs: list[dict[str, Any]] = []
        i = 0
        while i < len(messages):
            m = messages[i]
            if m["role"] == "assistant_tool":
                blocks: list[dict[str, Any]] = []
                if m.get("text"):
                    blocks.append({"type": "text", "text": m["text"]})
                for tc in m["tool_calls"]:
                    blocks.append({"type": "tool_use", "id": tc["id"], "name": tc["name"], "input": tc["arguments"]})
                ant_msgs.append({"role": "assistant", "content": blocks})
                i += 1
            elif m["role"] == "tool":
                tool_blocks: list[dict[str, Any]] = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    tm = messages[i]
                    tool_blocks.append({"type": "tool_result", "tool_use_id": tm["tool_call_id"], "content": tm["content"]})
                    i += 1
                ant_msgs.append({"role": "user", "content": tool_blocks})
            else:
                ant_msgs.append({"role": m["role"], "content": m["content"]})
                i += 1

        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": f"HikAgent-Fixer/{VERSION}",
        }
        payload = {
            "model": self.model,
            "max_tokens": 4096,
            "temperature": self.temperature,
            "system": system_prompt,
            "tools": ant_tools,
            "messages": ant_msgs,
        }
        data = self._post_json(url, headers, payload)
        text_parts: list[str] = []
        parsed_calls: list[dict[str, Any]] = []
        for blk in data.get("content") or []:
            btype = blk.get("type")
            if btype == "text":
                text_parts.append(str(blk.get("text") or ""))
            elif btype == "tool_use":
                parsed_calls.append(
                    {
                        "id": str(blk.get("id") or ""),
                        "name": str(blk.get("name") or ""),
                        "arguments": blk.get("input") if isinstance(blk.get("input"), dict) else {},
                    }
                )
        return {"text": "\n".join(text_parts).strip(), "tool_calls": parsed_calls}


def build_local_context_banner(work_dir: Path) -> str:
    cfg = _load_json_safe(work_dir / "config.json")
    nvrs = cfg.get("nvrs") if isinstance(cfg.get("nvrs"), list) else []
    nvr_lines = []
    for i, n in enumerate(nvrs, 1):
        if not isinstance(n, dict):
            continue
        scheme = "https" if n.get("use_https") else "http"
        pw_ok = "да" if n.get("password") else "ПУСТОЙ"
        nvr_lines.append(
            f"  #{i} id={n.get('id')} | {n.get('name')} | {scheme}://{n.get('host')}:{n.get('port')} | user={n.get('username')} | пароль_задан={pw_ok}"
        )
    ui_port = int((cfg.get("ui") or {}).get("port") or 8787)
    ui_up = False
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{ui_port}/api/config", timeout=1.0) as r:
            ui_up = r.status == 200
    except Exception:
        ui_up = False
    return (
        f"=== СРЕЗ ЭТОГО ПК ===\n"
        f"Папка HikAgent: {work_dir}\n"
        f"Python: {sys.executable} ({sys.version.split()[0]})\n"
        f"UI сервер 127.0.0.1:{ui_port}: {'ЗАПУЩЕН' if ui_up else 'НЕ ЗАПУЩЕН'}\n"
        f"Регистраторы в config.json ({len(nvr_lines)}):\n"
        + ("\n".join(nvr_lines) if nvr_lines else "  (пока нет настроенных регистраторов)")
    )


def interactive_setup_api(work_dir: Path) -> dict[str, Any]:
    cfg_path = work_dir / FIXER_CONFIG_NAME
    existing = _load_json_safe(cfg_path)
    print("\n=== Настройка API-модели для Hikvision AI Fixer ===")
    print("Выберите провайдера (ключ сохраняется ТОЛЬКО локально на этом ПК в fixer_config.json):\n")
    for idx, p in enumerate(PROVIDER_PRESETS, 1):
        print(f"  [{idx}] {p['label']}")

    def_idx = "1"
    if existing.get("provider"):
        for idx, p in enumerate(PROVIDER_PRESETS, 1):
            if p["id"] == existing["provider"]:
                def_idx = str(idx)
                break

    choice_s = input(f"\nНомер провайдера [{def_idx}]: ").strip() or def_idx
    try:
        preset = PROVIDER_PRESETS[max(0, min(len(PROVIDER_PRESETS) - 1, int(choice_s) - 1))]
    except ValueError:
        preset = PROVIDER_PRESETS[0]

    same_provider = existing.get("provider") == preset["id"]
    default_base = (existing.get("api_base") if same_provider else None) or preset["api_base"]
    default_model = (existing.get("model") if same_provider else None) or preset["default_model"]

    if preset["id"] == "custom":
        api_base = input(f"Base URL (с /v1) [{default_base}]: ").strip() or default_base
    else:
        api_base = input(f"API URL [Enter = {default_base}]: ").strip() or default_base

    print(f"Примеры моделей: {preset['hint']}")
    model = input(f"Модель [{default_model}]: ").strip() or default_model

    if preset["protocol"] == "ollama":
        api_key = ""
    else:
        old_key = str(existing.get("api_key") or "") if same_provider else ""
        key_prompt = "API-ключ (скрытый ввод, Enter — оставить текущий): " if old_key else "API-ключ (скрытый ввод, можно вставить правой кнопкой): "
        key_in = getpass.getpass(key_prompt).strip()
        api_key = key_in if key_in else old_key

    new_cfg = {
        "provider": preset["id"],
        "protocol": preset["protocol"],
        "api_base": api_base,
        "model": model,
        "api_key": api_key,
        "insecure_ssl": bool(existing.get("insecure_ssl", False)),
        "temperature": 0.2,
    }
    _save_json_safe(cfg_path, new_cfg)
    print(f"Сохранено -> {cfg_path} | Провайдер: {preset['id']} | Модель: {model}\n")
    return new_cfg


def run_agent_turn(
    llm: StdlibLLMClient,
    tools: LocalToolExecutor,
    history: list[dict[str, Any]],
    user_text: str,
    context_banner: str,
    max_steps: int = 24,
) -> str:
    full_system = SYSTEM_PROMPT + "\n\n" + context_banner
    history.append({"role": "user", "content": user_text})

    for step in range(1, max_steps + 1):
        t0 = time.time()
        try:
            res = llm.chat_step(full_system, history, TOOL_SPECS)
        except Exception as exc:
            err = f"Ошибка обращения к API ({llm.model}): {exc}"
            print(f"\n[!] {err}")
            return err

        dt_s = time.time() - t0
        text = res.get("text") or ""
        tcalls = res.get("tool_calls") or []

        if tcalls:
            if text:
                print(f"\n[ИИ · {dt_s:.1f}s] {text}")
            history.append({"role": "assistant_tool", "text": text, "tool_calls": tcalls})
            for tc in tcalls:
                args_preview = json.dumps(tc["arguments"], ensure_ascii=False)
                if len(args_preview) > 120:
                    args_preview = args_preview[:117] + "..."
                print(f"  -> [{step}/{max_steps}] {tc['name']}({args_preview})", flush=True)
                out = tools.dispatch(tc["name"], tc["arguments"])
                # Trim giant outputs safely
                if len(out) > 16000:
                    out = out[:15500] + "\n... [вывод обрезан]"
                history.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "name": tc["name"],
                        "content": out,
                    }
                )
            continue

        history.append({"role": "assistant", "content": text})
        print(f"\n=== ИИ-инженер ({llm.model}, {dt_s:.1f}s) ===\n{text}\n")
        return text

    msg = f"Достигнут лимит шагов ({max_steps}). Напишите «продолжай», если нужно добить задачу."
    print(f"\n[!] {msg}\n")
    return msg


def main(argv: list[str] | None = None) -> int:
    _configure_stdio()
    ap = argparse.ArgumentParser(prog="hik-fixer", description="Автономный ИИ-инженер для HikAgent через любой быстрый API")
    ap.add_argument("--dir", default="", help="Путь к папке HikAgent")
    ap.add_argument("--setup", action="store_true", help="Перенастроить провайдера/ключ/модель API")
    ap.add_argument("--auto", action="store_true", help="Сразу запустить полную авто-диагностику и починку")
    ap.add_argument("--chat", action="store_true", help="Сразу открыть прямой чат с моделью без меню выбора")
    ap.add_argument("--ask", nargs="+", help="Выполнить одну конкретную задачу и выйти")
    args = ap.parse_args(argv)

    work_dir = detect_work_dir(args.dir)
    cfg_path = work_dir / FIXER_CONFIG_NAME
    fcfg = _load_json_safe(cfg_path)

    print(f"=== Hikvision AI Fixer v{VERSION} (Zero-Dependency) ===")
    print(f"Рабочая папка: {work_dir}")
    print(f"Защита: пароли NVR из config.json и API-ключ НЕ отправляются во внешний ИИ.\n")

    env_key = os.environ.get("HIK_FIXER_API_KEY", "").strip()
    if env_key and (args.setup or not fcfg.get("api_key")):
        preset0 = PROVIDER_PRESETS[0]
        fcfg = {
            "provider": os.environ.get("HIK_FIXER_PROVIDER", "").strip() or preset0["id"],
            "protocol": os.environ.get("HIK_FIXER_PROTOCOL", "").strip() or preset0["protocol"],
            "api_base": os.environ.get("HIK_FIXER_API_BASE", "").strip() or preset0["api_base"],
            "model": os.environ.get("HIK_FIXER_MODEL", "").strip() or preset0["default_model"],
            "api_key": env_key,
            "insecure_ssl": bool(fcfg.get("insecure_ssl", False)),
            "temperature": 0.2,
        }
        _save_json_safe(cfg_path, fcfg)
        print(f"API настроен из HIK_FIXER_API_KEY -> {fcfg['provider']} ({fcfg['model']})\n")
    elif args.setup or not fcfg.get("api_base") or not fcfg.get("model"):
        fcfg = interactive_setup_api(work_dir)

    def _persist_insecure() -> None:
        fcfg["insecure_ssl"] = True
        _save_json_safe(cfg_path, fcfg)

    llm = StdlibLLMClient(fcfg, on_insecure_ssl_fallback=_persist_insecure)
    is_local_model = _is_local_url(llm.api_base)
    tools = LocalToolExecutor(work_dir, local_llm=is_local_model)
    banner = build_local_context_banner(work_dir)
    if is_local_model:
        banner += (
            "\nРежим: 100% ЛОКАЛЬНАЯ МОДЕЛЬ (данные не покидают этот ПК). "
            "Если пользователь пришлёт IP, логины и пароли регистраторов/камер — сразу сохрани их через upsert_nvr / update_nvr_setting, "
            "проверь каждый NVR через probe_nvr_auth, почини проблемы и перезапусти сервер через restart_hikagent_ui."
        )
    print(banner)
    print(f"Активная модель: {llm.model} ({llm.protocol} -> {llm.api_base})\n")

    history: list[dict[str, Any]] = []

    if args.ask:
        run_agent_turn(llm, tools, history, " ".join(args.ask), banner)
        return 0

    if args.auto:
        run_agent_turn(llm, tools, history, AUTO_FIX_TASK, banner)
    elif args.chat:
        print("Чат с локальным ИИ-инженером открыт (данные никуда не уходят).")
        print("Скиньте сюда IP, логины и пароли регистраторов (или введите /auto) — настрою всё сам.")
    else:
        print("Выберите режим запуска:")
        print("  [1] Авто-диагностика и починка всего прямо сейчас (рекомендуется)")
        print("  [2] Свободный чат с ИИ-инженером")
        print("  [3] Сменить API-провайдера / модель / ключ")
        mode = input("\nВыбор [1]: ").strip() or "1"
        if mode == "3":
            fcfg = interactive_setup_api(work_dir)
            llm = StdlibLLMClient(fcfg, on_insecure_ssl_fallback=_persist_insecure)
            tools.local_llm = _is_local_url(llm.api_base)
            mode = input("Запустить авто-починку сейчас? (y/n) [y]: ").strip().lower()
            if mode in ("", "y", "yes", "д", "да"):
                run_agent_turn(llm, tools, history, AUTO_FIX_TASK, banner)
        elif mode == "1":
            run_agent_turn(llm, tools, history, AUTO_FIX_TASK, banner)

    print("Интерактивный режим (команды: /auto, /model, /status, /reset, /exit).")
    while True:
        try:
            q = input("\nВы> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if not q:
            continue
        if q.lower() in ("/exit", "/quit", "exit", "quit"):
            return 0
        if q.lower() == "/reset":
            history.clear()
            print("Контекст диалога очищен.")
            continue
        if q.lower() == "/status":
            banner = build_local_context_banner(work_dir)
            print("\n" + banner)
            continue
        if q.lower() == "/model":
            fcfg = interactive_setup_api(work_dir)
            llm = StdlibLLMClient(fcfg, on_insecure_ssl_fallback=_persist_insecure)
            print(f"Переключено на: {llm.model}")
            continue
        if q.lower() == "/auto":
            banner = build_local_context_banner(work_dir)
            run_agent_turn(llm, tools, history, AUTO_FIX_TASK, banner)
            continue

        banner = build_local_context_banner(work_dir)
        run_agent_turn(llm, tools, history, q, banner)


if __name__ == "__main__":
    raise SystemExit(main())
