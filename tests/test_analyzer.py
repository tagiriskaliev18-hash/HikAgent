from pathlib import Path
import random

from PIL import Image, ImageDraw

from hikagent.analyzer import analyze_image


def _make_noisy_frame(path: Path, shift: int = 0) -> None:
    rng = random.Random(42 + shift)
    img = Image.new("RGB", (320, 180), (40, 50, 70))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40 + shift, 40, 120 + shift, 120], fill=(160, 180, 200))
    for _ in range(400):
        draw.point((rng.randint(0, 319), rng.randint(0, 179)), fill=(rng.randint(20, 220), 100, 140))
    img.save(path, format="JPEG")


def test_analyzer_normal_and_frozen(tmp_path: Path) -> None:
    f1 = tmp_path / "cam1.jpg"
    f2 = tmp_path / "cam1_dup.jpg"
    f3 = tmp_path / "cam1_moved.jpg"
    _make_noisy_frame(f1, shift=0)
    _make_noisy_frame(f2, shift=0)
    _make_noisy_frame(f3, shift=45)

    res_ok = analyze_image(f1, prev_image_path=f3)
    assert res_ok["status"] == "ok"
    assert res_ok["issues"] == []
    assert res_ok["frozen_diff"] is not None and res_ok["frozen_diff"] > 2.0

    res_frozen = analyze_image(f2, prev_image_path=f1)
    assert res_frozen["status"] == "warning"
    assert any("Зависший" in x for x in res_frozen["issues"])


def test_analyzer_black_bright_flat_corrupt(tmp_path: Path) -> None:
    black = tmp_path / "black.jpg"
    Image.new("RGB", (160, 90), (2, 2, 2)).save(black)
    r_black = analyze_image(black)
    assert r_black["status"] == "warning"
    assert any("Чёрный" in x for x in r_black["issues"])

    bright = tmp_path / "bright.jpg"
    Image.new("RGB", (160, 90), (253, 253, 253)).save(bright)
    r_bright = analyze_image(bright)
    assert r_bright["status"] == "warning"
    assert any("засветка" in x for x in r_bright["issues"])

    flat = tmp_path / "flat.jpg"
    Image.new("RGB", (160, 90), (110, 110, 110)).save(flat)
    r_flat = analyze_image(flat)
    assert r_flat["status"] == "warning"
    assert any("Однотонное" in x for x in r_flat["issues"])

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not-a-jpeg")
    r_corrupt = analyze_image(corrupt)
    assert r_corrupt["status"] == "error"
