"""Pixel parity for full-image detection and export probes. No model is needed."""
import numpy as np
import pytest
from PIL import Image

from core.config import DEFAULT_CONFIG
from core.detect import _imgutil, face, ocr, pipeline, qr


def pattern(mode):
    pixels = np.random.default_rng(5).integers(0, 256, (533, 1033, 4), dtype=np.uint8)
    image = Image.fromarray(pixels).convert(mode)
    if mode == "P":
        image.info["transparency"] = 0
    if mode == "RGB":
        image.info["transparency"] = image.getpixel((20, 13))
    return image


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P", "L", "LA", "CMYK"])
def test_probe_pixels_equal_full_conversion_including_boundaries(mode):
    image = pattern(mode)
    with _imgutil.on_white(image) as reference:
        expected = np.array(reference)[:, :, ::-1]
    assert np.array_equal(_imgutil.to_bgr(image), expected)
    for box in [(-1, -3, 15, 6), (15, 11, 500, 512), (900, 446, 300, 100), (1035, 540, 0, 0)]:
        actual, offset, bounds = _imgutil.detector_input(image, box)
        original, origin = _imgutil.crop(expected, box)
        assert bounds == image.size and offset == origin
        assert np.array_equal(actual, original) and actual.flags.c_contiguous


def test_analysis_converts_once_without_retaining_another_images_pixels(monkeypatch):
    seen = []

    def record(image, **kwargs):
        pixels, offset, bounds = _imgutil.detector_input(image, None)
        assert not pixels.flags.writeable
        assert offset == (0, 0) and bounds == (50, 30)
        seen.append(pixels)
        return []

    for module, name in [(ocr, "detect_text_blocks"), (qr, "detect_qr"), (face, "detect_faces")]:
        monkeypatch.setattr(module, name, record)
    for color in ("red", "blue"):
        assert not pipeline.analyze(Image.new("RGB", (50, 30), color)).warnings
    assert len(seen) == 6 and seen[0] is seen[1] is seen[2] and seen[3] is seen[4] is seen[5]
    assert seen[0][0, 0].tolist() == [0, 0, 255]
    assert seen[3][0, 0].tolist() == [255, 0, 0]


def test_region_detectors_only_convert_their_crop_and_keep_qr_margin(monkeypatch):
    image = Image.new("RGBA", (1200, 1000), (20, 30, 40, 110))
    roi = (3, 825, 136, 160)
    sizes = []
    convert = _imgutil.to_bgr

    def record(tile):
        sizes.append(tile.size)
        return convert(tile)

    monkeypatch.setattr(_imgutil, "to_bgr", record)
    monkeypatch.setattr(ocr, "_run_engine", lambda *args: [])
    monkeypatch.setattr(qr, "pyzbar_available", lambda: False)
    monkeypatch.setattr(qr, "cv2_available", lambda: False)
    monkeypatch.setattr(face, "_probe_mediapipe", lambda cfg: (True, None))
    monkeypatch.setattr(face, "_detect_mediapipe", lambda *args: [])
    ocr.detect_text_blocks(image, roi=roi)
    face.detect_faces(image, roi=roi)
    qr.detect_qr(image, roi=roi)
    expanded = qr._expand_for_quiet_zone(roi, *image.size, DEFAULT_CONFIG.qr)
    assert sizes == [roi[2:], roi[2:], expanded[2:]]
    assert expanded[2] > roi[2] and expanded[3] > roi[3]
