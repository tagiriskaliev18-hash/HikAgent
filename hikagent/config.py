"""Configuration management for HikAgent (portable across Windows hosts)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "nvr": {
        "host": "",
        "port": 80,
        "rtsp_port": 554,
        "service_port": 8000,
        "use_https": False,
        "username": "admin",
        "password": "",
        "channel_count_hint": 0,
        "snapshot_stream": "main",
    },
    "storage": {
        "snapshots_dir": str(BASE_DIR / "snapshots"),
        "keep_days": 60,
    },
    "schedule": {
        "morning": "08:30",
        "evening": "20:30",
    },
    "analysis": {
        "black_mean_threshold": 14.0,
        "bright_mean_threshold": 244.0,
        "flat_std_threshold": 4.5,
        "frozen_diff_threshold": 1.2,
    },
    "notifications": {
        "windows_toast": True,
        "notify_on_ok": False,
    },
    "llm": {
        "ollama_url": "http://127.0.0.1:11434",
        "model": "huihui_ai/qwen3-abliterated:8b",
        "temperature": 0.25,
        "think": False,
    },
    "ui": {
        "host": "127.0.0.1",
        "port": 8787,
    },
}


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def resolve_snapshots_dir(cfg: dict[str, Any]) -> Path:
    raw = str(cfg.get("storage", {}).get("snapshots_dir") or "").strip()
    if not raw:
        return BASE_DIR / "snapshots"
    p = Path(raw)
    return p if p.is_absolute() else (BASE_DIR / p)


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return copy.deepcopy(DEFAULT_CONFIG)
    return _deep_merge(DEFAULT_CONFIG, raw)


def save_config(cfg: dict[str, Any], path: Path | str | None = None) -> Path:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    merged = _deep_merge(DEFAULT_CONFIG, cfg)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def is_nvr_configured(cfg: dict[str, Any]) -> bool:
    nvr = cfg.get("nvr", {})
    return bool(str(nvr.get("host", "")).strip() and str(nvr.get("username", "")).strip() and str(nvr.get("password", "")))


def mask_config(cfg: dict[str, Any]) -> dict[str, Any]:
    masked = copy.deepcopy(cfg)
    nvr = masked.setdefault("nvr", {})
    pw = str(nvr.get("password") or "")
    nvr["password_set"] = bool(pw)
    nvr["password"] = "***" if pw else ""
    return masked
