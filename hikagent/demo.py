"""Synthetic multi-NVR demo telemetry frames used ONLY when no real NVR is configured."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont
    _HAS_PIL = True
except Exception:  # pragma: no cover
    Image = ImageDraw = ImageFont = None  # type: ignore[assignment]
    _HAS_PIL = False

from .analyzer import analyze_image

DEMO_NVRS = [
    {
        "id": "demo-office",
        "name": "Офис Главный (DEMO)",
        "host": "192.168.1.64 (DEMO)",
        "model": "DS-7608NI-K2/8P",
        "cameras": [
            {"channel": 1, "name": "Въезд КПП-1", "ip": "192.168.1.101", "mode": "ok"},
            {"channel": 2, "name": "Ресепшен", "ip": "192.168.1.102", "mode": "ok"},
            {"channel": 3, "name": "Коридор 1 этаж", "ip": "192.168.1.103", "mode": "ok"},
            {"channel": 4, "name": "Парковка Запад", "ip": "192.168.1.104", "mode": "offline"},
            {"channel": 5, "name": "Турникет Вход", "ip": "192.168.1.105", "mode": "ok"},
            {"channel": 6, "name": "Стоянка Двор", "ip": "192.168.1.106", "mode": "ok"},
        ],
    },
    {
        "id": "demo-warehouse",
        "name": "Склад и Периметр (DEMO)",
        "host": "192.168.1.65 (DEMO)",
        "model": "DS-7604NI-K1",
        "cameras": [
            {"channel": 1, "name": "Рампа Загрузки", "ip": "192.168.1.111", "mode": "frozen"},
            {"channel": 2, "name": "Серверная", "ip": "192.168.1.112", "mode": "dark"},
            {"channel": 3, "name": "Ворота Склад", "ip": "192.168.1.113", "mode": "ok"},
            {"channel": 4, "name": "Периметр Север", "ip": "192.168.1.114", "mode": "ok"},
        ],
    },
]


def _load_osd_font(size: int = 12) -> Any:
    for cand in (
        r"C:\Windows\Fonts\DejaVuSansMono.ttf",
        r"C:\Windows\Fonts\consola.ttf",
        r"C:\Windows\Fonts\arial.ttf",
    ):
        p = Path(cand)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _draw_scene(cam: dict[str, Any], slot: str, out_path: Path, seed_offset: int) -> None:
    if not _HAS_PIL:
        return
    w, h = 640, 360
    mode = cam["mode"]
    rng = random.Random(cam["channel"] * 97 + seed_offset)
    font = _load_osd_font(12)

    if mode == "dark":
        img = Image.new("RGB", (w, h), (6, 7, 10))
        draw = ImageDraw.Draw(img)
        draw.rectangle([18, 18, w - 18, h - 18], outline=(20, 24, 34), width=1)
        draw.text((26, 24), f"CH {cam['channel']:02d}  {cam['name']}", fill=(60, 70, 90), font=font)
        img.save(out_path, format="JPEG", quality=85)
        return

    if mode == "offline":
        img = Image.new("RGB", (w, h), (13, 14, 21))
        draw = ImageDraw.Draw(img)
        for y in range(0, h, 24):
            draw.line([(0, y), (w, y)], fill=(22, 25, 36), width=1)
        draw.rectangle([20, 20, w - 20, h - 20], outline=(80, 28, 34), width=1)
        draw.text((190, 162), "NO VIDEO SIGNAL  //  RTSP TIMEOUT", fill=(239, 68, 68), font=font)
        draw.text((26, 26), f"CH {cam['channel']:02d}  {cam['name']}  ({cam['ip']})", fill=(150, 160, 180), font=font)
        img.save(out_path, format="JPEG", quality=85)
        return

    is_evening = slot == "evening"
    bg = (16, 20, 30) if is_evening else (34, 42, 56)
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    horizon_y = 148
    sky = (20, 26, 40) if is_evening else (46, 58, 78)
    draw.rectangle([0, 0, w, horizon_y], fill=sky)
    for x in range(-120, w + 160, 56):
        draw.line([(w // 2 + (x - w // 2) // 3, horizon_y), (x, h)], fill=(45, 55, 72) if is_evening else (70, 84, 106), width=1)
    for y in range(horizon_y, h, 28):
        draw.line([(0, y), (w, y)], fill=(40, 48, 64) if is_evening else (64, 76, 98), width=1)

    b1_x = 50 + (cam["channel"] * 23) % 140
    draw.rectangle([b1_x, 76, b1_x + 150, horizon_y], fill=(28, 34, 48), outline=(74, 88, 112))
    draw.rectangle([b1_x + 220, 92, b1_x + 340, horizon_y], fill=(24, 30, 42), outline=(64, 78, 100))

    shift = 0 if mode == "frozen" else rng.randint(15, 190)
    vx = 140 + shift
    draw.rectangle([vx, 218, vx + 84, 260], fill=(92, 112, 144), outline=(170, 194, 224))
    draw.rectangle([vx + 10, 224, vx + 40, 238], fill=(14, 20, 30))
    if not is_evening:
        draw.ellipse([w - 96, 36, w - 58, 74], fill=(180, 195, 220))
    else:
        draw.ellipse([vx + 76, 232, vx + 92, 246], fill=(220, 245, 255))

    for _ in range(260):
        px = rng.randint(0, w - 1)
        py = rng.randint(0, h - 1)
        v = rng.randint(55, 125)
        draw.point((px, py), fill=(v, v + 6, v + 14))

    draw.rectangle([0, 0, w, 28], fill=(9, 11, 16))
    stamp = "08:30:04" if slot == "morning" else "20:30:06"
    draw.text((14, 7), f"CAM {cam['channel']:02d} // {cam['name'].upper()}   2026-12-07 {stamp}", fill=(205, 216, 232), font=font)
    img.save(out_path, format="JPEG", quality=88)


def _write_svg_scene(cam: dict[str, Any], slot: str, out_path: Path) -> None:
    mode = cam["mode"]
    stamp = "08:30:04" if slot == "morning" else "20:30:06"
    is_evening = slot == "evening"
    bg = "#06070a" if mode == "dark" else ("#0d0e15" if mode == "offline" else ("#10141e" if is_evening else "#222a38"))
    sky = "#06070a" if mode in ("dark", "offline") else ("#141a28" if is_evening else "#2e3a4e")
    label = f"CAM {cam['channel']:02d} // {cam['name'].upper()}   2026-12-07 {stamp}"
    mid = ""
    if mode == "offline":
        mid = '<text x="320" y="180" text-anchor="middle" fill="#ef4444" font-family="monospace" font-size="14">NO VIDEO SIGNAL  //  RTSP TIMEOUT</text>'
    elif mode != "dark":
        vx = 180 if mode == "frozen" else (160 + (cam["channel"] * 27) % 140)
        mid = (
            '<line x1="0" y1="148" x2="640" y2="148" stroke="#3b4860" stroke-width="1"/>'
            '<rect x="64" y="84" width="140" height="64" fill="#1c2230" stroke="#4a5870"/>'
            '<rect x="280" y="96" width="120" height="52" fill="#181e2a" stroke="#404e64"/>'
            f'<rect x="{vx}" y="218" width="84" height="42" fill="#5c7090" stroke="#aac2e0"/>'
        )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360" width="640" height="360">'
        f'<rect width="640" height="360" fill="{bg}"/>'
        f'<rect width="640" height="148" fill="{sky}"/>'
        f"{mid}"
        '<rect width="640" height="28" fill="#090b10"/>'
        f'<text x="14" y="18" fill="#cdd8e8" font-family="monospace" font-size="12">{label}</text>'
        "</svg>"
    )
    out_path.write_text(svg, encoding="utf-8")


def ensure_demo_archive(snapshots_dir: Path, nvr_id: str | None = None) -> dict[str, Any]:
    """Create deterministic multi-NVR demo runs in snapshots/_demo so UI works out-of-the-box."""
    demo_root = snapshots_dir / "_demo"
    date_str = "2026-12-07"
    per_nvr_latest: dict[str, dict[str, Any]] = {}

    for n_idx, nvr in enumerate(DEMO_NVRS):
        nid = nvr["id"]
        for s_idx, slot in enumerate(("morning", "evening")):
            run_dir = demo_root / date_str / nid / slot
            run_dir.mkdir(parents=True, exist_ok=True)
            cams_out: list[dict[str, Any]] = []
            for cam in nvr["cameras"]:
                ch = cam["channel"]
                ext = "jpg" if _HAS_PIL else "svg"
                fname = f"ch{ch:02d}_demo.{ext}"
                img_path = run_dir / fname
                if not img_path.exists():
                    if _HAS_PIL:
                        _draw_scene(cam, slot, img_path, seed_offset=0 if cam["mode"] == "frozen" else (n_idx * 17 + s_idx * 41))
                    else:
                        _write_svg_scene(cam, slot, img_path)

                prev_img = (demo_root / date_str / nid / "morning" / fname) if slot == "evening" else None
                if cam["mode"] == "offline":
                    status, issues, online = "offline", ["Канал оффлайн (RTSP таймаут порта 554)"], False
                    metrics = {"width": 640, "height": 360, "mean_luma": 18.2, "std_luma": 8.4, "frozen_diff": None}
                elif _HAS_PIL:
                    an = analyze_image(img_path, prev_image_path=prev_img)
                    status, issues, online = an["status"], an["issues"], True
                    if cam["mode"] == "frozen" and slot == "morning":
                        status, issues = "ok", []
                    metrics = {
                        "width": an["width"],
                        "height": an["height"],
                        "mean_luma": an["mean_luma"],
                        "std_luma": an["std_luma"],
                        "frozen_diff": an["frozen_diff"],
                    }
                else:
                    online = True
                    if cam["mode"] == "dark":
                        status, issues = "warning", ["Чёрный / слишком тёмный кадр"]
                        metrics = {"width": 640, "height": 360, "mean_luma": 6.5, "std_luma": 2.1, "frozen_diff": None}
                    elif cam["mode"] == "frozen" and slot == "evening":
                        status, issues = "warning", ["Зависший кадр (совпадает с предыдущим снимком)"]
                        metrics = {"width": 640, "height": 360, "mean_luma": 44.0, "std_luma": 16.5, "frozen_diff": 0.0}
                    else:
                        status, issues = "ok", []
                        metrics = {"width": 640, "height": 360, "mean_luma": 42.0, "std_luma": 18.0, "frozen_diff": 12.4}

                cams_out.append(
                    {
                        "nvr_id": nid,
                        "nvr_name": nvr["name"],
                        "channel": ch,
                        "stream_id": ch * 100 + 1,
                        "name": cam["name"],
                        "ip": cam["ip"],
                        "online": online,
                        "status": status,
                        "issues": issues,
                        "method": "isapi" if online else "none",
                        "image_url": f"/snapshots/_demo/{date_str}/{nid}/{slot}/{fname}",
                        "image_path": str(img_path),
                        "captured_at": "08:30:04" if slot == "morning" else "20:30:06",
                        "metrics": metrics,
                    }
                )

            ok_c = sum(1 for c in cams_out if c["status"] == "ok")
            warn_c = sum(1 for c in cams_out if c["status"] == "warning")
            off_c = sum(1 for c in cams_out if c["status"] in ("offline", "error"))
            report = {
                "ok": True,
                "demo_mode": True,
                "nvr_id": nid,
                "nvr_name": nvr["name"],
                "date": date_str,
                "slot": slot,
                "timestamp": f"{date_str} {'08:30:10' if slot == 'morning' else '20:30:12'}",
                "host": nvr["host"],
                "error": None,
                "nvr_info": {"ok": True, "device_name": nvr["name"], "model": nvr["model"], "firmware": "V4.74.000"},
                "hdd": [{"id": "1", "name": f"HDD {n_idx + 1} (4 TB)", "status": "ok", "capacity_mb": 3815447, "free_mb": 942100, "healthy": True}],
                "cameras": cams_out,
                "summary": {"total": len(cams_out), "ok": ok_c, "warning": warn_c, "offline": off_c},
            }
            (run_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
            per_nvr_latest[nid] = report

    if nvr_id and nvr_id in per_nvr_latest:
        return per_nvr_latest[nvr_id]

    all_cams: list[dict[str, Any]] = []
    all_hdd: list[dict[str, Any]] = []
    for nvr in DEMO_NVRS:
        r = per_nvr_latest[nvr["id"]]
        all_cams.extend(r["cameras"])
        all_hdd.extend(r["hdd"])
    return {
        "ok": True,
        "demo_mode": True,
        "nvr_id": "all",
        "nvr_name": "Все регистраторы (DEMO)",
        "date": date_str,
        "slot": "evening",
        "timestamp": f"{date_str} 20:30:12",
        "host": "2 DEMO NVR",
        "error": None,
        "hdd": all_hdd,
        "cameras": all_cams,
        "summary": {
            "total": len(all_cams),
            "ok": sum(1 for c in all_cams if c["status"] == "ok"),
            "warning": sum(1 for c in all_cams if c["status"] == "warning"),
            "offline": sum(1 for c in all_cams if c["status"] in ("offline", "error")),
        },
    }
