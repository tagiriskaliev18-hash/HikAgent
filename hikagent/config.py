"""Multi-NVR configuration management for HikAgent v2 (portable across Windows hosts)."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config.json"

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")

DEFAULT_NVR_TEMPLATE: dict[str, Any] = {
    "id": "nvr-1",
    "name": "Регистратор 1",
    "host": "",
    "port": 80,
    "rtsp_port": 554,
    "service_port": 8000,
    "use_https": False,
    "username": "admin",
    "password": "",
    "channel_count_hint": 0,
    "snapshot_stream": "main",
    "channel_overrides": {},
}

DEFAULT_CONFIG: dict[str, Any] = {
    "nvrs": [],
    "storage": {
        "snapshots_dir": str(BASE_DIR / "snapshots"),
        "meta_dir": "",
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
        "provider": "ollama",
        "ollama_url": "http://127.0.0.1:11434",
        "api_base": "",
        "api_key": "",
        "model": "huihui_ai/qwen3-abliterated:8b",
        "temperature": 0.25,
        "think": False,
    },
    "ui": {
        "host": "127.0.0.1",
        "port": 8787,
    },
}


def make_nvr_id(name: str, host: str = "", existing_ids: set[str] | None = None) -> str:
    raw = _SLUG_RE.sub("-", (name or host or "nvr").strip().lower()).strip("-")
    base = raw[:28] if raw else "nvr"
    used = existing_ids or set()
    if base not in used:
        return base
    i = 2
    while f"{base}-{i}" in used:
        i += 1
    return f"{base}-{i}"


def normalize_nvr(item: dict[str, Any], index: int = 1, existing_ids: set[str] | None = None) -> dict[str, Any]:
    out = copy.deepcopy(DEFAULT_NVR_TEMPLATE)
    out.update({k: v for k, v in item.items() if k != "password_set"})
    out["host"] = str(out.get("host") or "").strip()
    out["username"] = str(out.get("username") or "admin").strip()
    out["password"] = str(out.get("password") or "")
    out["port"] = int(out.get("port") or (443 if out.get("use_https") else 80))
    out["rtsp_port"] = int(out.get("rtsp_port") or 554)
    out["service_port"] = int(out.get("service_port") or 8000)
    out["use_https"] = bool(out.get("use_https", False))
    out["channel_count_hint"] = int(out.get("channel_count_hint") or 0)
    out["snapshot_stream"] = str(out.get("snapshot_stream") or "main").lower()
    raw_ov = out.get("channel_overrides")
    out["channel_overrides"] = copy.deepcopy(raw_ov) if isinstance(raw_ov, dict) else {}
    out["name"] = str(out.get("name") or f"Регистратор {index}").strip() or f"Регистратор {index}"
    raw_id = str(out.get("id") or "").strip()
    clean_id = _SLUG_RE.sub("-", raw_id.lower()).strip("-")
    if not clean_id or (existing_ids is not None and clean_id in existing_ids):
        clean_id = make_nvr_id(out["name"], out["host"], existing_ids)
    out["id"] = clean_id
    return out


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


def resolve_meta_dir(cfg: dict[str, Any]) -> Path:
    """Directory for internal JSON/MD reports & latest_multi.json (keeps snapshots_dir pure JPG when set)."""
    storage = cfg.get("storage", {})
    raw = str(storage.get("meta_dir") or "").strip()
    if raw:
        p = Path(raw)
        return p if p.is_absolute() else (BASE_DIR / p)
    if storage.get("clean_snapshots_only"):
        return BASE_DIR / ".meta"
    return resolve_snapshots_dir(cfg)


def get_nvrs(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    raw_list = cfg.get("nvrs")
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    if isinstance(raw_list, list) and raw_list:
        for idx, item in enumerate(raw_list, 1):
            if not isinstance(item, dict):
                continue
            norm = normalize_nvr(item, index=idx, existing_ids=seen)
            seen.add(norm["id"])
            result.append(norm)
        return result

    # Legacy single-NVR migration
    legacy = cfg.get("nvr")
    if isinstance(legacy, dict) and str(legacy.get("host") or "").strip():
        norm = normalize_nvr(legacy, index=1, existing_ids=seen)
        result.append(norm)
    return result


def get_nvr_by_id(cfg: dict[str, Any], nvr_id: str | None = None) -> dict[str, Any] | None:
    nvrs = get_nvrs(cfg)
    if not nvrs:
        return None
    if not nvr_id:
        return nvrs[0]
    for item in nvrs:
        if item["id"] == nvr_id:
            return item
    return None


def cfg_for_nvr(cfg: dict[str, Any], nvr: dict[str, Any]) -> dict[str, Any]:
    """Build a single-NVR config dict compatible with HikvisionClient(cfg)."""
    sub = copy.deepcopy(cfg)
    sub["nvr"] = copy.deepcopy(nvr)
    return sub


def load_config(path: Path | str | None = None) -> dict[str, Any]:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not cfg_path.exists():
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["nvr"] = copy.deepcopy(DEFAULT_NVR_TEMPLATE)
        return cfg
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except Exception:
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["nvr"] = copy.deepcopy(DEFAULT_NVR_TEMPLATE)
        return cfg
    if not isinstance(raw, dict):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        cfg["nvr"] = copy.deepcopy(DEFAULT_NVR_TEMPLATE)
        return cfg

    merged = _deep_merge(DEFAULT_CONFIG, raw)
    nvrs = get_nvrs(merged)
    merged["nvrs"] = nvrs
    # Keep legacy `nvr` synced with primary NVR for backward compatibility
    merged["nvr"] = copy.deepcopy(nvrs[0]) if nvrs else copy.deepcopy(DEFAULT_NVR_TEMPLATE)
    return merged


def save_config(cfg: dict[str, Any], path: Path | str | None = None) -> Path:
    cfg_path = Path(path) if path else DEFAULT_CONFIG_PATH
    merged = _deep_merge(DEFAULT_CONFIG, cfg)
    nvrs = get_nvrs(merged)
    merged["nvrs"] = nvrs
    merged.pop("nvr", None)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def is_nvr_configured(cfg: dict[str, Any]) -> bool:
    for nvr in get_nvrs(cfg):
        if str(nvr.get("host", "")).strip() and str(nvr.get("username", "")).strip() and str(nvr.get("password", "")):
            return True
    return False


def mask_config(cfg: dict[str, Any]) -> dict[str, Any]:
    masked = copy.deepcopy(cfg)
    masked_nvrs: list[dict[str, Any]] = []
    for nvr in get_nvrs(masked):
        item = copy.deepcopy(nvr)
        pw = str(item.get("password") or "")
        item["password_set"] = bool(pw)
        item["password"] = "***" if pw else ""
        ov_map = item.get("channel_overrides")
        if isinstance(ov_map, dict):
            masked_ov: dict[str, Any] = {}
            for ch_k, ov in ov_map.items():
                if not isinstance(ov, dict):
                    continue
                ov_copy = copy.deepcopy(ov)
                cpw = str(ov_copy.get("password") or "")
                ov_copy["password_set"] = bool(cpw)
                ov_copy["password"] = "***" if cpw else ""
                masked_ov[str(ch_k)] = ov_copy
            item["channel_overrides"] = masked_ov
        masked_nvrs.append(item)
    masked["nvrs"] = masked_nvrs
    if masked_nvrs:
        masked["nvr"] = copy.deepcopy(masked_nvrs[0])
    else:
        nvr0 = copy.deepcopy(DEFAULT_NVR_TEMPLATE)
        nvr0["password_set"] = False
        masked["nvr"] = nvr0

    llm = masked.setdefault("llm", {})
    ak = str(llm.get("api_key") or "")
    llm["api_key_set"] = bool(ak)
    llm["api_key"] = "***" if ak else ""
    return masked
