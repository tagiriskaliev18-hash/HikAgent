"""Local Ollama AI assistant with Hikvision diagnostic & capture tools."""

from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from typing import Any

from .capture import list_archive_dates, load_run, run_capture
from .config import cfg_for_nvr, get_nvr_by_id, get_nvrs, is_nvr_configured, resolve_meta_dir, resolve_snapshots_dir
from .demo import ensure_demo_archive
from .hikvision import HikvisionClient
from .scheduler import get_tasks_status

_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

SYSTEM_PROMPT = """Ты — инженер систем видеонаблюдения Hikvision и сетевой диагностики, работающий локально на ПК пользователя.
Твоя задача — помогать с любыми вопросами по камерам Hikvision, NVR/DVR регистраторам, подключениям (ISAPI, RTSP 554, HTTP 80/443, сервисный порт 8000, PoE-питание, SADP, iVMS-4200, потоки main/sub 101/102, жёсткие диски).

Правила работы:
1. Если пользователь спрашивает о текущем состоянии камер, регистратора, дисков, сети, расписании, архиве снимков или о том, идёт ли запись видео в архив на HDD — ОБЯЗАТЕЛЬНО сначала вызови подходящий инструмент (`get_nvr_status`, `list_cameras`, `check_archive_recording`, `diagnose_network`, `capture_camera`, `capture_all`, `list_snapshot_dates`, `get_report`, `get_schedule_status`). Никогда не выдумывай статусы и числа.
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
                        "enum": ["morning", "evening"],
                        "description": "Папка снимков: morning (Утро) или evening (Вечер).",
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
            "description": "Показать список дат в архиве снимков (Утро/Вечер) и количество проблем в них.",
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
                    "slot": {"type": "string", "description": "morning (Утро) или evening (Вечер), необязательно."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_archive_recording",
            "description": "Проверить по реальным данным NVR (/ISAPI/ContentMgmt/search и /record/tracks), записывается ли видео каждой камеры в архив на жёсткий диск, и выявить камеры, которые показывают онлайн, но НЕ пишут в архив.",
            "parameters": {
                "type": "object",
                "properties": {
                    "window_hours": {
                        "type": "integer",
                        "description": "Глубина проверки архива в часах (по умолчанию 24).",
                    }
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


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 15.0,
    extra_headers: dict[str, str] | None = None,
    direct: bool = True,
) -> tuple[int, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"User-Agent": "HikAgent/2.3"}
    if data is not None:
        headers["Content-Type"] = "application/json; charset=utf-8"
    if extra_headers:
        headers.update(extra_headers)

    def _attempt(unverified_ssl: bool) -> tuple[int, Any]:
        handlers: list[Any] = []
        if direct:
            handlers.append(urllib.request.ProxyHandler({}))
        if url.lower().startswith("https://") and unverified_ssl:
            handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), json.loads(raw)

    try:
        return _attempt(False)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return int(exc.code), raw
    except urllib.error.URLError as exc:
        reason_s = str(getattr(exc, "reason", exc))
        if url.lower().startswith("https://") and ("CERTIFICATE_VERIFY_FAILED" in reason_s or "SSL" in reason_s.upper()):
            try:
                return _attempt(True)
            except urllib.error.HTTPError as exc2:
                raw2 = exc2.read().decode("utf-8", errors="replace") if exc2.fp else str(exc2)
                return int(exc2.code), raw2
        raise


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
    """Tool-calling AI assistant (local Ollama, remote OpenAI-compatible API, + built-in direct tool fallback)."""

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        llm = cfg.get("llm", {})
        self.provider = str(llm.get("provider") or "ollama").strip().lower()
        self.ollama_url = str(llm.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        self.api_base = str(llm.get("api_base") or "").rstrip("/")
        self.api_key = str(llm.get("api_key") or "").strip()
        self.model = str(llm.get("model") or "huihui_ai/qwen3-abliterated:8b")
        self.temperature = float(llm.get("temperature") or 0.25)
        self.think = bool(llm.get("think", False))

    def _latest_report(self) -> dict[str, Any]:
        snap_dir = resolve_snapshots_dir(self.cfg)
        meta_dir = resolve_meta_dir(self.cfg)
        if is_nvr_configured(self.cfg):
            multi_file = meta_dir / "latest_multi.json"
            if multi_file.exists():
                try:
                    data = json.loads(multi_file.read_text(encoding="utf-8"))
                    if isinstance(data, dict) and data:
                        nvrs = get_nvrs(self.cfg)
                        all_cams: list[dict[str, Any]] = []
                        all_hdd: list[dict[str, Any]] = []
                        hosts: list[str] = []
                        for n in nvrs:
                            r = data.get(n["id"])
                            if not r:
                                continue
                            hosts.append(f"{n['name']} ({n['host']})")
                            all_cams.extend(r.get("cameras", []))
                            all_hdd.extend(r.get("hdd", []))
                        if all_cams or hosts:
                            return {
                                "ok": True,
                                "demo_mode": False,
                                "host": ", ".join(hosts),
                                "hdd": all_hdd,
                                "cameras": all_cams,
                                "summary": {
                                    "total": len(all_cams),
                                    "ok": sum(1 for c in all_cams if c["status"] == "ok"),
                                    "warning": sum(1 for c in all_cams if c["status"] == "warning"),
                                    "offline": sum(1 for c in all_cams if c["status"] in ("offline", "error")),
                                },
                            }
                except Exception:
                    pass
            # Live metadata across all configured NVRs
            all_cams = []
            all_hdd = []
            hosts = []
            for nvr in get_nvrs(self.cfg):
                hv = HikvisionClient(cfg_for_nvr(self.cfg, nvr))
                ch = hv.list_channels(timeout=5)
                hdd = hv.get_hdd_status(timeout=5)
                hosts.append(f"{nvr['name']} ({nvr['host']})")
                all_hdd.extend(hdd.get("disks", []))
                for c in ch.get("channels", []):
                    all_cams.append(
                        {
                            "nvr_id": nvr["id"],
                            "nvr_name": nvr["name"],
                            "channel": c["channel"],
                            "name": c["name"],
                            "ip": c.get("ip", ""),
                            "online": c["online"],
                            "status": "ok" if c["online"] else "offline",
                            "issues": [] if c["online"] else [f"Оффлайн ({c.get('raw_status', '')})"],
                        }
                    )
            return {
                "ok": bool(all_cams),
                "demo_mode": False,
                "host": ", ".join(hosts),
                "hdd": all_hdd,
                "cameras": all_cams,
                "summary": {
                    "total": len(all_cams),
                    "ok": sum(1 for c in all_cams if c["status"] == "ok"),
                    "warning": 0,
                    "offline": sum(1 for c in all_cams if c["status"] != "ok"),
                },
            }
        return ensure_demo_archive(snap_dir)

    def _run_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        snap_dir = resolve_snapshots_dir(self.cfg)
        meta_dir = resolve_meta_dir(self.cfg)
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
            return run_capture(self.cfg, slot=None, channels_filter=[ch], notify=False)

        if name == "capture_all":
            slot = str(args.get("slot") or "").strip() or None
            if slot not in (None, "morning", "evening"):
                slot = None
            if not is_nvr_configured(self.cfg):
                return {"ok": False, "demo_mode": True, "error": "NVR не настроен. Настройте IP/логин/пароль для живого снимка."}
            return run_capture(self.cfg, slot=slot, notify=True)

        if name == "diagnose_network":
            host = str(args.get("host") or "").strip() or None
            ch = int(args["channel"]) if args.get("channel") else None
            if not host and not is_nvr_configured(self.cfg):
                return {"ok": False, "demo_mode": True, "error": "NVR не настроен и IP не указан."}
            nvr0 = get_nvr_by_id(self.cfg)
            client_cfg = cfg_for_nvr(self.cfg, nvr0) if nvr0 else self.cfg
            return HikvisionClient(client_cfg).diagnose_network(host=host, channel=ch)

        if name == "list_snapshot_dates":
            if is_nvr_configured(self.cfg):
                return {"demo_mode": False, "dates": list_archive_dates(meta_dir)}
            return {"demo_mode": True, "dates": list_archive_dates(snap_dir / "_demo")}

        if name == "get_report":
            d = str(args.get("date") or "").strip()
            s = str(args.get("slot") or "").strip()
            base = meta_dir if is_nvr_configured(self.cfg) else (snap_dir / "_demo")
            if d and s:
                rep = load_run(base, d, s)
                return rep or {"ok": False, "error": f"Отчёт за {d}/{s} не найден"}
            return self._latest_report()

        if name == "check_archive_recording":
            win_h = int(args.get("window_hours") or 24)
            if not is_nvr_configured(self.cfg):
                return {
                    "ok": False,
                    "demo_mode": True,
                    "error": "NVR не настроен. Настройте регистратор для проверки реального архива HDD.",
                }
            all_ch: list[dict[str, Any]] = []
            per_nvr: list[dict[str, Any]] = []
            for nvr in get_nvrs(self.cfg):
                hv = HikvisionClient(cfg_for_nvr(self.cfg, nvr))
                r = hv.check_archive_recording(window_hours=win_h, active_threshold_min=15, timeout=5)
                per_nvr.append(
                    {
                        "nvr_name": nvr["name"],
                        "host": nvr.get("host", ""),
                        "ok": r.get("ok", False),
                        "nvr_time": r.get("nvr_time", ""),
                        "summary": r.get("summary", {}),
                        "error": r.get("error"),
                    }
                )
                for c in r.get("channels") or []:
                    all_ch.append(
                        {
                            "nvr": f"{nvr['name']} ({nvr.get('host', '')})",
                            "channel": c["channel"],
                            "name": c.get("name"),
                            "online": c.get("online"),
                            "status": c.get("status"),
                            "online_not_recording": c.get("online_not_recording"),
                            "last_end": c.get("last_end"),
                            "minutes_ago": c.get("minutes_ago"),
                            "note": c.get("note"),
                        }
                    )
            return {
                "ok": True,
                "demo_mode": False,
                "nvrs": per_nvr,
                "online_not_recording": [c for c in all_ch if c.get("online_not_recording")],
                "channels": all_ch,
            }

        if name == "get_schedule_status":
            return {"schedule_config": self.cfg.get("schedule", {}), "windows_tasks": get_tasks_status()}

        return {"ok": False, "error": f"Неизвестный инструмент: {name}"}

    def _offline_tool_fallback(self, user_message: str, reason: str, t0: float) -> dict[str, Any]:
        """Execute real Hikvision diagnostic tools directly when no LLM server is running locally."""
        low = user_message.lower()
        tool_trace: list[dict[str, Any]] = []
        lines: list[str] = []

        ch_match = re.search(r"(?:ch|канал|камер[ауеы]?)\s*#?\s*(\d{1,2})", low)
        ch_num = int(ch_match.group(1)) if ch_match else 0

        if any(k in low for k in ("сеть", "порт", "ping", "пинг", "диагност", "554", "8000", "подключ")):
            res = self._run_tool("diagnose_network", {"channel": ch_num} if ch_num else {})
            tool_trace.append({"name": "diagnose_network", "args": {"channel": ch_num} if ch_num else {}, "summary": "diagnose_network()"})
            if not res.get("ok") and res.get("error"):
                lines.append(f"**Диагностика сети:** {res['error']}")
            else:
                ports_s = ", ".join(
                    f"`{p}`: {'OPEN (' + str(v.get('latency_ms')) + ' мс)' if v.get('open') else 'CLOSED'}"
                    for p, v in (res.get("ports") or {}).items()
                )
                lines.append(f"**Диагностика NVR `{res.get('host')}`:**")
                lines.append(f"- Ping: **{'OK' if res.get('ping_ok') else 'FAIL'}**")
                lines.append(f"- Порты: {ports_s}")
                dev = res.get("isapi_device_info") or {}
                if dev:
                    lines.append(
                        f"- ISAPI: **{'OK' if dev.get('ok') else 'ERR'}** ({dev.get('device_name') or dev.get('model') or dev.get('error') or '-'})"
                    )

        if any(k in low for k in ("диск", "hdd", "архив", "дат", "память", "запис", "пишет", "не пиш")):
            st = self._run_tool("get_nvr_status", {})
            dts = self._run_tool("list_snapshot_dates", {})
            tool_trace.append({"name": "get_nvr_status", "args": {}, "summary": "get_nvr_status()"})
            tool_trace.append({"name": "list_snapshot_dates", "args": {}, "summary": "list_snapshot_dates()"})
            if any(k in low for k in ("архив", "запис", "пишет", "не пиш")) and is_nvr_configured(self.cfg):
                rec = self._run_tool("check_archive_recording", {"window_hours": 24})
                tool_trace.append({"name": "check_archive_recording", "args": {"window_hours": 24}, "summary": "check_archive_recording(24h)"})
                ch_rec = rec.get("channels") or []
                on_no = rec.get("online_not_recording") or []
                rec_ok = sum(1 for c in ch_rec if c.get("status") == "recording")
                rec_idle = sum(1 for c in ch_rec if c.get("status") == "idle")
                rec_no = sum(1 for c in ch_rec if c.get("status") == "not_recording")
                lines.append(f"**Проверка записи в архив NVR (HDD):** пишут `{rec_ok}`, пауза/события `{rec_idle}`, не пишут `{rec_no}` (всего `{len(ch_rec)}`)")
                if on_no:
                    lines.append("**ВНИМАНИЕ — камеры онлайн, но НЕ записывают в архив:**")
                    for c in on_no[:12]:
                        lines.append(f"- `{c['nvr']}` **CH {int(c['channel']):02d} · {c.get('name')}** — {c.get('note')}")
                else:
                    lines.append("- Все онлайн-камеры имеют записи в архиве.")
            disks = st.get("hdd") or []
            lines.append("**Диски NVR (HDD):**")
            if not disks:
                lines.append("- Информация о HDD не получена.")
            for d in disks:
                free_gb = round((d.get("free_mb") or 0) / 1024, 1)
                cap_gb = round((d.get("capacity_mb") or 0) / 1024, 1)
                lines.append(f"- **{d.get('name')}**: `{d.get('status')}` (свободно {free_gb} / {cap_gb} ГБ)")
            dates = dts.get("dates") or []
            if dates:
                lines.append(f"- Архив снимков: {len(dates)} дн. (последняя дата `{dates[0]['date']}`)")

        if any(k in low for k in ("расписан", "планиров", "задач", "утро", "вечер")):
            sch = self._run_tool("get_schedule_status", {})
            tool_trace.append({"name": "get_schedule_status", "args": {}, "summary": "get_schedule_status()"})
            lines.append("**Планировщик Windows:**")
            for k, v in (sch.get("windows_tasks") or {}).items():
                lines.append(f"- `{k}`: {'установлена' if v.get('installed') else 'не установлена'} (след: `{v.get('next_run') or '-'}`)")

        if not lines or any(k in low for k in ("проблем", "оффлайн", "камер", "статус", "сломал", "почему", "не работает")):
            only_p = "проблем" in low or "оффлайн" in low
            cam_res = self._run_tool("list_cameras", {"only_problems": only_p})
            tool_trace.append({"name": "list_cameras", "args": {"only_problems": only_p}, "summary": f"list_cameras(only_problems={only_p})"})
            cams = cam_res.get("cameras") or []
            if ch_num:
                cams = [c for c in cams if int(c.get("channel") or 0) == ch_num] or cams
            if only_p and not cams:
                lines.append("**Проблемных камер не обнаружено** — все каналы в норме.")
            else:
                lines.append(f"**Камеры ({len(cams)}):**")
                for c in cams[:16]:
                    iss = "; ".join(c.get("issues") or []) or "OK"
                    lines.append(f"- **CH {int(c['channel']):02d} · {c.get('name')}** (`{c.get('ip') or '-'}`): `{str(c.get('status')).upper()}` — {iss}")
                if any(c.get("status") != "ok" for c in cams):
                    lines.append("")
                    lines.append("**Что проверить по проблемным каналам:** PoE-питание и патч-корд на регистраторе/коммутаторе, ping IP камеры, порт `554` (RTSP) и пароль канала в NVR.")

        lines.append("")
        lines.append(f"*(Выполнено встроенными инструментами диагностики без LLM: {reason}. Для свободного ИИ-чата подключите Ollama или удалённый OpenAI API в «Настройках».)*")
        return {
            "ok": True,
            "reply": "\n".join(lines),
            "tool_calls": tool_trace,
            "model": "direct-tools",
            "elapsed_ms": round((time.perf_counter() - t0) * 1000),
        }

    def _chat_openai(self, messages: list[dict[str, Any]], t0: float) -> dict[str, Any]:
        base = self.api_base.rstrip("/")
        if not base:
            return self._offline_tool_fallback(messages[-1]["content"], "API URL не задан", t0)
        if base.endswith("/chat/completions"):
            endpoint = base
        elif base.endswith(("/v1", "/openai", "/v1beta/openai")):
            endpoint = f"{base}/chat/completions"
        else:
            endpoint = f"{base}/v1/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        is_local = any(h in base for h in ("127.0.0.1", "localhost", "192.168.", "10."))
        is_gemini = "generativelanguage.googleapis.com" in endpoint.lower()
        primary_model = self.model or "default"
        model_chain = [primary_model]
        if is_gemini:
            for fb in ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-flash-lite-latest"):
                if fb not in model_chain:
                    model_chain.append(fb)
        active_model = primary_model
        tool_trace: list[dict[str, Any]] = []

        for _ in range(5):
            status = 0
            data: Any = None
            last_exc: Exception | None = None
            try_order = [active_model] + [m for m in model_chain if m != active_model]
            for idx_m, cand_model in enumerate(try_order):
                attempts = 2 if idx_m == 0 else 1
                for att in range(attempts):
                    payload = {
                        "model": cand_model,
                        "messages": messages,
                        "tools": TOOLS_SCHEMA,
                        "temperature": self.temperature,
                        "stream": False,
                    }
                    try:
                        status, data = _http_json(
                            "POST",
                            endpoint,
                            payload=payload,
                            timeout=90.0,
                            extra_headers=headers,
                            direct=is_local,
                        )
                        last_exc = None
                    except Exception as exc:
                        last_exc = exc
                        status, data = 0, None
                    if status == 200 and isinstance(data, dict):
                        active_model = cand_model
                        break
                    # Retry / failover on transient overload or rate-limit
                    if status in (429, 500, 502, 503, 504):
                        if att + 1 < attempts:
                            time.sleep(0.8)
                            continue
                        break
                    # Non-transient error (e.g. 401/403) — try fallback only on 404 model retired
                    if status == 404:
                        break
                    break
                if status == 200 and isinstance(data, dict):
                    break
                if status not in (0, 404, 429, 500, 502, 503, 504):
                    break

            if last_exc is not None:
                return self._offline_tool_fallback(messages[-1]["content"], f"API недоступен ({last_exc})", t0)
            if status != 200 or not isinstance(data, dict):
                detail = str(data)[:160] if data else ""
                return self._offline_tool_fallback(messages[-1]["content"], f"API HTTP {status} {detail}".strip(), t0)

            choices = data.get("choices") or []
            if not choices:
                return self._offline_tool_fallback(messages[-1]["content"], "пустой ответ API", t0)
            msg = choices[0].get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                reply = _strip_think(msg.get("content") or msg.get("reasoning_content") or "")
                return {
                    "ok": True,
                    "reply": reply or "Готово.",
                    "tool_calls": tool_trace,
                    "model": active_model,
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000),
                }

            messages.append(msg)
            for tc in tool_calls:
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or {}
                if isinstance(raw_args, str):
                    try:
                        raw_args = json.loads(raw_args)
                    except Exception:
                        raw_args = {}
                result = self._run_tool(fn_name, raw_args if isinstance(raw_args, dict) else {})
                tool_trace.append({"name": fn_name, "args": raw_args, "summary": f"{fn_name}({json.dumps(raw_args, ensure_ascii=False)})"})
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id") or fn_name,
                        "name": fn_name,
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

    def chat(self, user_message: str, history: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        t0 = time.perf_counter()
        messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        for item in (history or [])[-8:]:
            role = item.get("role")
            content = item.get("content")
            if role in ("user", "assistant") and isinstance(content, str):
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": user_message})

        if self.provider == "openai" and self.api_base:
            return self._chat_openai(messages, t0)

        tool_trace: list[dict[str, Any]] = []
        endpoint = f"{self.ollama_url}/api/chat"

        for _ in range(5):
            payload = {
                "model": self.model,
                "messages": messages,
                "tools": TOOLS_SCHEMA,
                "stream": False,
                "think": self.think,
                "options": {"temperature": self.temperature, "num_ctx": 8192},
            }
            try:
                status, data = _http_json("POST", endpoint, payload=payload, timeout=90.0)
                if status != 200 or not isinstance(data, dict):
                    return self._offline_tool_fallback(user_message, f"Ollama HTTP {status}", t0)
            except Exception as exc:
                return self._offline_tool_fallback(user_message, f"Ollama не запущен ({exc})", t0)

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
