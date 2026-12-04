"""人脸裁剪构图单元测试."""

import io
from typing import cast

from PIL import Image

from api.routers.image import _compose_face_fallback, _detect_face, _face_crop_left


def test_face_is_centered_with_padding():
    face = (1100, 300, 160, 160)
    target_width = 710

    left = _face_crop_left(face, 1600, target_width)

    face_center = 1100 + 80
    assert abs((face_center - left) - target_width // 2) <= 1
    assert left <= 1100
    assert left + target_width >= 1260


def test_wide_face_keeps_both_sides_inside_crop():
    face = (92, 24, 170, 205)
    target_width = 207

    left = _face_crop_left(face, 356, target_width)

    assert left < 92
    assert left + target_width > 262


def test_small_face_is_detected_after_upscale(monkeypatch):
    calls = 0

    def fake_face_box(_data):
        nonlocal calls
        calls += 1
        return None if calls == 1 else (200, 100, 40, 40)

    monkeypatch.setattr("api.routers.image._face_box", fake_face_box)
    source = Image.new("RGB", (330, 186), "gray")
    output = io.BytesIO()
    source.save(output, format="JPEG")

    assert _detect_face(output.getvalue()) == (100, 50, 20, 20)


def test_no_face_fallback_keeps_complete_landscape_image():
    source = Image.new("RGB", (100, 50), "red")
    source.paste((0, 0, 255), (50, 0, 100, 50))

    result = _compose_face_fallback(source, 71, 100)

    assert result.size == (71, 100)
    left = cast(tuple[int, int, int], result.getpixel((0, 50)))
    right = cast(tuple[int, int, int], result.getpixel((70, 50)))
    assert left[0] > left[2]
    assert right[2] > right[0]


def test_face_near_source_edge_is_kept_inside_crop():
    face = (1450, 200, 120, 120)
    target_width = 710

    left = _face_crop_left(face, 1600, target_width)

    assert 0 <= left <= 1600 - target_width
    assert left <= 1450
    assert left + target_width >= 1570
