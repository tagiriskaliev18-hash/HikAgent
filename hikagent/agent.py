"""Local Ollama AI assistant with Hikvision diagnostic & capture tools."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any

from .capture import list_archive_dates, load_run, run_capture
from .config import is_nvr_configured, resolve_snapshots_dir
from .demo import ensure_demo_archive
from .hikvision import HikvisionClient
from .scheduler import get_tasks_status

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

SYSTEM_PROMPT = """Ты — инженер систем видеонаблюдения Hikvision и сетевой диагностики, работающий локально на ПК пользователя (RTX 3070 + Ollama).
Твоя задача — помогать с любыми вопросами по камерам Hikvision, NVR/DVR регистраторам, подключениям (ISAPI, RTSP 554, HTTP 80/443, сервисный порт 8000, PoE-питание, SADP, iVMS-4200, потоки main/sub 101/102, жёсткие диски).

Правила работы:
1. Если пользователь спрашивает о текущем состоянии камер, регистратора, дисков, сети, расписании или архиве снимков — ОБЯЗАТЕЛЬНО сначала вызови подходящий инструмент (`get_nvr_status`, `list_cameras`, `diagnose_network`, `capture_camera`, `capture_all`, `list_snapshot_dates`, `get_report`, `get_schedule_status`). Никогда не выдумывай статусы и числа.
2. Если NVR ещё не настроен (`demo_mode: true`), честно скажи, что сейчас активен демо-режим, и подскажи, как подключить реальный регистратор (`hik-agent setup` или кнопка «Настройки» в интерфейсе), но всё равно отвечай по существу вопроса (используй демо-данные как пример только с пометкой DEMO).
3. Отвечай на русском языке, кратко, структурно и практически (с точными командами, портами, шагами проверки PoE/кабеля/RTSP/учётных данных)."""

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_nvr_status",
            "description": "Получить общий статус регистратора Hikvision (модель, прошивка, состояние дисков HDD, сводка по камерам).",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_cameras",
            "description": "Показать список камер из последнего прогона или опроса NVR (канал, имя, IP, статус, проблемы).",
            "parameters": {
                "type": "object",
                "properties": {
                    "only_problems": {
                        "type": "boolean",
                        "description": "Если true — вернуть только проблемные (offline/warning/error) камеры.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "capture_camera",
            "description": "Сделать свежий снимок одной конкретной камеры по номеру канала и проверить качество кадра.",
            "parameters": {
                "type": "object",
                "properties": {
                    "channel": {"type": "integer", "description": "Номер канала камеры (например 1, 4)."}
                },
                "required": ["channel"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "capture_all",
            "description": "Снять кадры со всех камер регистратора прямо сейчас в папку с текущей датой.",
            "parameters": {
                "type": "object",
                "properties": {
                    "slot": {
                        "type": "string",
                        "enum": ["morning", "evening", "manual"],
                        "description": "Слот папки: morning, evening или manual.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "diagnose_network",
            "description": "Провести сетевую диагностику NVR или IP-камеры: ping, открытость TCP портов (80, 443, 554, 8000), ISAPI и RTSP-проба.",
            "parameters": {
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "IP или хост (если пусто — используется IP настроенного NVR)."},
                    "channel": {"type": "integer", "description": "Опционально: номер канала для проверки RTSP/ISAPI снимка."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_snapshot_dates",
            "description": "Показать список дат в архиве снимков (morning/evening/manual) и количество проблем в них.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_report",
            "description": "Прочитать подробный отчёт снимков за выбранную дату и слот (или последний отчёт).",
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string", "description": "Дата YYYY-MM-DD (необязательно)."},
                    "slot": {"type": "string", "description": "morning, evening или manual (необязательно)."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_schedule_status",
            "description": "Проверить статус утренней и вечерней задач в Планировщике Windows.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]


_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(method: str, url: str, payload: dict[str, Any] | None = None, timeout: float = 15.0) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": "HikAgent/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with _DIRECT_OPENER.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), raw


def list_ollama_models(ollama_url: str = "http://127.0.0.1:11434") -> dict[str, Any]:
    url = ollama_url.rstrip("/") + "/api/tags"
    try:
        status, data = _http_json("GET", url, timeout=1.2)
        if status != 200 or not isinstance(data, dict):
            return {"online": False, "models": [], "error": f"HTTP {status}"}
        models = [m.get("name", "") for m in data.get("models", []) if m.get("name")]
        return {"online": True, "models": models, "error": None}
    except Exception as exc:
        return {"online": False, "models": [], "error": str(exc)}


def _strip_think(text: str) -> str:
    return _THINK_RE.sub("", text or "").strip()


class HikvisionAgent:
    """Tool-calling local Ollama assistant for Hikvision NVR & cameras."""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        llm = cfg.get("llm", {})
        self.ollama_url = str(llm.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        self.model = str(llm.get("model") or "huihui_ai/qwen3-abliterated:8b")
        self.temperature = float(llm.get("temperature") or 0.25)
        self.think = bool(llm.get("think", False))

    def _latest_report(self) -> dict[str, Any]:
        snap_dir = resolve_snapshots_dir(self.cfg)
        if is_nvr_configured(self.cfg):
            latest_file = snap_dir / "latest_status.json"
            if latest_file.exists():
                try:
                    return json.loads(latest_file.read_text(encoding="utf-8"))
                except Exception:
                    pass
            # Query NVR live metadata without saving if no snapshot run exists yet
            hv = HikvisionClient(self.cfg)
            dev = hv.get_device_info()
            ch = hv.list_channels()
            hdd = hv.get_hdd_status()
            cams = [
                {
                    "channel": c["channel"],
                    "name": c["name"],
                    "ip": c.get("ip", ""),
                    "online": c["online"],
                    "status": "ok" if c["online"] else "offline",
                    "issues": [] if c["online"] else [f"Оффлайн ({c.get('raw_status', '')})"],
                }
                for c in ch.get("channels", [])
            ]
            return {
                "ok": dev.get("ok") or ch.get("ok"),
                "demo_mode": False,
                "host": self.cfg.get("nvr", {}).get("host", ""),
                "nvr_info": dev,
                "hdd": hdd.get("disks", []),
                "cameras": cams,
                "summary": {
                    "total": len(cams),
                    "ok": sum(1 for c in cams if c["status"] == "ok"),
                    "warning": 0,
                    "offline": sum(1 for c in cams if c["status"] != "ok"),
                },
            }
        return ensure_demo_archive(snap_dir)

    def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        snap_dir = resolve_snapshots_dir(self.cfg)
        if name == "get_nvr_status":
            rep = self._latest_report()
            return {
                "demo_mode": rep.get("demo_mode", False),
                "host": rep.get("host"),
                "nvr_info": rep.get("nvr_info"),
                "hdd": rep.get("hdd", []),
                "summary": rep.get("summary", {}),
                "timestamp": rep.get("timestamp"),
                "error": rep.get("error"),
            }

        if name == "list_cameras":
            only_prob = bool(args.get("only_problems", False))
            rep = self._latest_report()
            cams = rep.get("cameras", [])
            if only_prob:
                cams = [c for c in cams if c.get("status") != "ok"]
            compact = [
                {
                    "channel": c.get("channel"),
                    "name": c.get("name"),
                    "ip": c.get("ip"),
                    "status": c.get("status"),
                    "issues": c.get("issues", []),
                    "captured_at": c.get("captured_at"),
                    "metrics": c.get("metrics"),
                }
                for c in cams
            ]
            return {"demo_mode": rep.get("demo_mode", False), "count": len(compact), "cameras": compact}

        if name == "capture_camera":
            ch = int(args.get("channel") or 1)
            if not is_nvr_configured(self.cfg):
                return {"ok": False, "demo_mode": True, "error": "NVR не настроен. Настройте IP/логин/пароль для живого снимка."}
            return run_capture(self.cfg, slot="manual", channels_filter=[ch], notify=False)

        if name == "capture_all":
            slot = str(args.get("slot") or "manual")
            if slot not in ("morning", "evening", "manual"):
                slot = "manual"
            if not is_nvr_configured(self.cfg):
                return {"ok": False, "demo_mode": True, "error": "NVR не настроен. Настройте IP/логин/пароль для живого снимка."}
            return run_capture(self.cfg, slot=slot, notify=True)

        if name == "diagnose_network":
            host = str(args.get("host") or "").strip() or None
            ch = int(args["channel"]) if args.get("channel") else None
            if not host and not is_nvr_configured(self.cfg):
                return {"ok": False, "demo_mode": True, "error": "NVR не настроен и IP не указан."}
            return HikvisionClient(self.cfg).diagnose_network(host=host, channel=ch)

        if name == "list_snapshot_dates":
            if is_nvr_configured(self.cfg):
                return {"demo_mode": False, "dates": list_archive_dates(snap_dir)}
            return {"demo_mode": True, "dates": list_archive_dates(snap_dir / "_demo")}

        if name == "get_report":
            d = str(args.get("date") or "").strip()
            s = str(args.get("slot") or "").strip()
            base = snap_dir if is_nvr_configured(self.cfg) else (snap_dir / "_demo")
            if d and s:
                rep = load_run(base, d, s)
                return rep or {"ok": False, "error": f"Отчёт за {d}/{s} не найден"}
            return self._latest_report()

        if name == "get_schedule_status":
            return {"schedule_config": self.cfg.get("schedule", {}), "windows_tasks": get_tasks_status()}

        return {"ok": False, "error": f"Неизвестный инструмент: {name}"}

    def chat(self, user_message: str, history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for item in (history or [])[-8:]:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str):
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": user_message})

        tool_trace: list[dict[str, Any]] = []
        endpoint = f"{self.ollama_url}/api/chat"

        for _ in range(5):
            payload = {
                "model": self.model,
                "messages": messages,
                "tools": TOOLS_SCHEMA,
                "stream": False,
                "think": self.think,
                "options": {"temperature": self.temperature},
            }
            try:
                status, data = _http_json("POST", endpoint, payload=payload, timeout=90.0)
                if status != 200 or not isinstance(data, dict):
                    return {
                        "ok": False,
                        "reply": f"Ошибка Ollama (HTTP {status}): {str(data)[:300]}",
                        "tool_calls": tool_trace,
                        "model": self.model,
                        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                    }
            except Exception as exc:
                return {
                    "ok": False,
                    "reply": f"Не удалось подключиться к локальному Ollama ({self.ollama_url}): {exc}",
                    "tool_calls": tool_trace,
                    "model": self.model,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                }

            msg = data.get("message", {})
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = _strip_think(msg.get("content") or "")
                return {
                    "ok": True,
                    "reply": reply or "Готово.",
                    "tool_calls": tool_trace,
                    "model": self.model,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                }

            messages.append(msg)
            for tc in tool_calls:
                fn = tc.get("function", {})
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except Exception:
                        raw_args = {}
                result = self._run_tool(fn_name, raw_args if isinstance(raw_args, dict) else {})
                summary = f"{fn_name}({json.dumps(raw_args, ensure_ascii=False)})"
                tool_trace.append({"name": fn_name, "args": raw_args, "summary": summary})
                messages.append(
                    {
                        "role": "tool",
                        "content": json.dumps(result, ensure_ascii=False),
                    }
                )

        return {
            "ok": True,
            "reply": "Достигнут лимит шагов диагностики; уточните вопрос по конкретной камере.",
            "tool_calls": tool_trace,
            "model": self.model,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        }
