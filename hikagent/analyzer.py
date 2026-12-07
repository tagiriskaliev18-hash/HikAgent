"""Snapshot quality & anomaly detector using Pillow (with pure-Python fallback if PIL is blocked)."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageChops, ImageStat
    _HAS_PIL = True
except Exception:  # pragma: no cover - fallback for strict corporate DLL policies
    Image = ImageChops = ImageStat = None  # type: ignore[assignment]
    _HAS_PIL = False

DEFAULT_THRESHOLDS = {
    "black_mean_threshold": 14.0,
    "bright_mean_threshold": 244.0,
    "flat_std_threshold": 4.5,
    "frozen_diff_threshold": 1.2,
}

_THUMB_SIZE = (160, 90)


def _load_gray_thumb(path: Path) -> tuple[Any, int, int]:
    with Image.open(path) as img:
        w, h = img.size
        thumb = img.convert("L").resize(_THUMB_SIZE, Image.Resampling.BILINEAR)
        return thumb, int(w), int(h)


def _fallback_analyze(image_path: Path, prev_image_path: Path | None) -> dict[str, Any]:
    raw = image_path.read_bytes()
    if len(raw) < 512 or not raw.startswith(b"\xff\xd8"):
        return {
            "status": "error",
            "issues": ["Повреждённый или пустой файл кадра"],
            "width": 0,
            "height": 0,
            "mean_luma": None,
            "std_luma": None,
            "frozen_diff": None,
        }
    issues: list[str] = []
    frozen_diff: float | None = None
    if prev_image_path is not None and prev_image_path.exists():
        h_cur = hashlib.sha256(raw).digest()
        h_prev = hashlib.sha256(prev_image_path.read_bytes()).digest()
        if h_cur == h_prev:
            frozen_diff = 0.0
            issues.append("Зависший кадр (совпадает с предыдущим снимком)")
        else:
            frozen_diff = 10.0
    return {
        "status": "warning" if issues else "ok",
        "issues": issues,
        "width": 0,
        "height": 0,
        "mean_luma": None,
        "std_luma": None,
        "frozen_diff": frozen_diff,
    }


def analyze_image(
    image_path: Path,
    prev_image_path: Path | None = None,
    thresholds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Analyze a camera snapshot for darkness, overexposure, flat signal, or frozen frame."""
    th = {**DEFAULT_THRESHOLDS, **(thresholds or {})}
    if not image_path.exists() or image_path.stat().st_size == 0:
        return {
            "status": "error",
            "issues": ["Повреждённый или пустой файл кадра"],
            "width": 0,
            "height": 0,
            "mean_luma": None,
            "std_luma": None,
            "frozen_diff": None,
        }

    if not _HAS_PIL:
        return _fallback_analyze(image_path, prev_image_path)

    try:
        thumb, width, height = _load_gray_thumb(image_path)
    except Exception:
        return {
            "status": "error",
            "issues": ["Повреждённый или пустой файл кадра"],
            "width": 0,
            "height": 0,
            "mean_luma": None,
            "std_luma": None,
            "frozen_diff": None,
        }

    stat = ImageStat.Stat(thumb)
    mean_luma = round(float(stat.mean[0]), 2)
    std_luma = round(float(stat.stddev[0]), 2)

    frozen_diff: float | None = None
    if prev_image_path is not None and prev_image_path.exists():
        try:
            prev_thumb, _, _ = _load_gray_thumb(prev_image_path)
            diff_img = ImageChops.difference(thumb, prev_thumb)
            frozen_diff = round(float(ImageStat.Stat(diff_img).mean[0]), 2)
        except Exception:
            frozen_diff = None

    issues: list[str] = []
    if mean_luma < float(th["black_mean_threshold"]):
        issues.append("Чёрный / слишком тёмный кадр (возможно, отключена ИК-подсветка или закрыт объектив)")
    if mean_luma > float(th["bright_mean_threshold"]):
        issues.append("Сильная засветка / белый кадр")
    if std_luma < float(th["flat_std_threshold"]):
        issues.append("Однотонное изображение / заглушка No Video")
    if frozen_diff is not None and frozen_diff < float(th["frozen_diff_threshold"]):
        issues.append("Зависший кадр (совпадает с предыдущим снимком)")

    status = "warning" if issues else "ok"
    return {
        "status": status,
        "issues": issues,
        "width": width,
        "height": height,
        "mean_luma": mean_luma,
        "std_luma": std_luma,
        "frozen_diff": frozen_diff,
    }
