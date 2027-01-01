"""Hard QR blocks, text-like warning candidates and oblique linear symbols."""

from unittest.mock import patch

import cv2
import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter

from app import delivery, selfcheck, service
from app.tests.test_everyday_fields import _bars, _code39, _ean
from photocheck.detectors.a_engine.core.detect import qr
from photocheck.detectors.a_engine.core.detect.qr_evidence import separated_text_rows


@pytest.mark.parametrize("make, code", [(selfcheck.barcode_probe, "CODE128"), (_ean, "EAN13"), (_code39, "CODE39")])
@pytest.mark.parametrize("angle", [0, 8, 15, 28, 41, 55, 70, 83, 90])
def test_oblique_code_complete_footprint(make, code, angle):
    image = make().rotate(angle, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white")
    canvas = Image.new("RGB", (image.width + 140, image.height + 130), "white")
    canvas.paste(image, (80, 60))
    for decode in (True, False) if qr.pyzbar_available() else (False,):
        with patch.object(qr, "pyzbar_available", return_value=decode):
            hits = qr.detect_qr(canvas, roi=(70, 50, image.width + 20, image.height + 20))
        assert len(hits) == 1
        hit = hits[0]
        assert hit.symbology == (code if decode else "LINEAR")
        assert hit.decodable == decode
        if not decode:
            assert hit.payload is None
        x, y, w, h = hit.bbox
        ink = np.asarray(canvas.convert("L")) < 128
        assert ink.any()
        ink[y:y + h, x:x + w] = False
        assert not ink.any()
        assert 63 <= x and 43 <= y and x + w < canvas.width and y + h < canvas.height


@pytest.mark.parametrize("make", [selfcheck.barcode_probe, _ean, _code39])
@pytest.mark.parametrize("angle", [0, 15, 41, 70, 90])
@pytest.mark.skipif(not qr.pyzbar_available(), reason="requires linear decoding")
def test_moderate_blur_keeps_full_symbol(make, angle):
    image = make().rotate(angle, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white")
    hits = qr.detect_qr(image.filter(ImageFilter.GaussianBlur(1)))
    assert len(hits) == 1 and hits[0].decodable
    x, y, w, h = hits[0].bbox
    ink = np.asarray(image.convert("L")) < 128
    ink[y:y + h, x:x + w] = False
    assert not ink.any()


def test_decorations_and_separate_barcodes():
    for angle in [0, 7, 38, 90]:
        image = _bars("10" * 46).rotate(angle, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white")
        assert not qr.detect_qr(image)
    canvas = Image.new("RGB", (1080, 410), "white")
    for i, angle in enumerate((26, -32)):
        part = selfcheck.barcode_probe().rotate(angle, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white")
        canvas.paste(part, (i * 536, 10))
    hits = qr.detect_qr(canvas)
    assert len(hits) == 2
    assert {h.bbox[0] > 500 for h in hits} == {True, False}


def test_oblique_barcode_inside_a_form_border():
    canvas = Image.new("RGB", (700, 500), "white")
    part = selfcheck.barcode_probe().rotate(41, expand=True, resample=Image.Resampling.BICUBIC, fillcolor="white")
    canvas.paste(part, (80, 50))
    ImageDraw.Draw(canvas).rectangle((10, 10, 680, 480), outline="black", width=3)
    hits = qr.detect_qr(canvas)
    assert len(hits) == 1
    x, y, w, h = hits[0].bbox
    assert 10 < x < x + w < 680 and 10 < y < y + h < 480
    ink = np.asarray(canvas.convert("L")) < 128
    ink[y:y + h, x:x + w] = False
    assert not ink[20:470, 20:670].any()


def rows():
    image = Image.new("L", (340, 340), 255)
    pen = ImageDraw.Draw(image)
    for top in range(40, 320, 75):
        for x in range(30, 310, 24):
            pen.rectangle((x, top, x + 16, top + 26), outline=0, width=3)
            pen.line((x, top, x + 16, top + 26), 0, width=2)
    return image


def test_gaps_alone_do_not_exclude_a_real_or_damaged_code():
    import qrcode

    rect = (10, 10, 320, 320)
    assert separated_text_rows(np.array(rows()), rect)
    for value in (0, 255):
        assert not separated_text_rows(np.full((340, 340), value, dtype=np.uint8), rect)
    qr_image = qrcode.make("synthetic-check").convert("L").resize((340, 340), Image.Resampling.NEAREST)
    assert not separated_text_rows(np.asarray(qr_image), rect)
    pen = ImageDraw.Draw(qr_image)
    for y in (100, 205):
        pen.rectangle((0, y, 340, y + 32), fill=255)
    assert not separated_text_rows(np.asarray(qr_image), rect)
    with_finder = rows()
    pen = ImageDraw.Draw(with_finder)
    for inset, value in ((0, 255), (5, 0), (10, 255), (15, 0)):
        pen.rectangle((24 + inset, 30 + inset, 68 - inset, 74 - inset), fill=value)
    assert not separated_text_rows(np.asarray(with_finder), rect)


@pytest.mark.parametrize("decode", ["empty", "payload", "error"])
def test_overlapping_dense_text_requires_manual_confirmation(tmp_path, decode):
    path = tmp_path / "test.png"
    rows().save(path)
    box = [10, 10, 320, 320]
    quad = np.float32([[[10, 10], [330, 10], [330, 330], [10, 330]]])
    candidates = []
    with patch.object(cv2, "QRCodeDetector") as factory:
        detector = factory.return_value
        detector.detectMulti.return_value = True, quad
        if decode == "error":
            detector.decode.side_effect = cv2.error("synthetic")
        else:
            detector.decode.return_value = ("" if decode == "empty" else "fixture", None)
        # Existing callers which cannot display a manual prompt must still block.
        assert service._find_uncovered_qr_like(path, {"items": []}) == ("completed", [box])
        status, hard = service._find_uncovered_qr_like(path, {"items": []}, text_candidates=candidates)
    assert candidates == ([box] if decode == "empty" else [])
    assert hard == ([] if decode == "empty" else [box])
    report = {
        "plan_revision": 1, "region_state": "passed", "plan_regions": [{"id": "one"}],
        "checks": [{"region_id": "one", "status": "passed"}],
        "full_recheck": {"image_id": "sample", "detections": [], "unplanned": [],
                         "warnings": [], "retained_count": 0, "unplanned_count": 0},
        "qr_probe_status": status, "undecoded_qr": hard, "qr_text_candidates": candidates, "exiftool": True,
        "metadata": {"status": "verified", "source": [], "output": []}, "decisions": {"retain": 0},
        "warnings": [],
    }
    verification = {"image_id": "sample", "plan_revision": 1}
    outcome = delivery.decide(report, "sample", verification)
    assert outcome["delivery"]["mode"] == ("confirm" if decode == "empty" else "blocked")
    assert outcome["disposal_state"] == ("pending" if decode == "empty" else "failed")
    report["undecoded_qr"] = [[12, 12, 62, 62]]
    assert delivery.decide(report, "sample", verification)["delivery"]["mode"] == "blocked"
