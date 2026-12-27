"""Passwords are continuous tokens even when their contents look like field delimiters."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app import service
from photocheck.detectors.a_engine.core.detect import ocr
from photocheck.detectors.a_engine.core.detect.fields import detect_fields
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock
from photocheck.network_guard import OfflineGuard


TOKENS = ("Demo;tail7", "Demo|tail7", "DemoQQtail7", "QQword8", ";tail8", "a|bc7",
          "Demo；end8", "Demo｜end8", "Demo;QQ:24680", "x" * 64 + ";end8")


@pytest.mark.parametrize("layout", ["inline", "cell", "below"])
def test_complete_token_reserves_embedded_labels(layout):
    for i, value in enumerate(TOKENS):
        label = TextBlock("登录密码：", (20, 10, 100, 24), 1)
        if layout == "inline":
            rows = [TextBlock(label.text + value, (20, 10, 300, 24), 1)]
        else:
            x, y = (150, 10) if layout == "cell" else (20, 45)
            rows = [label, TextBlock(value, (x, y, 210, 24), 1)]
        found, spans = detect_fields(rows, "demo", [])
        assert [d.subtype for d in found] == ["password"], i
        assert spans[len(rows)-1] == [(len(rows[-1].text) - len(value), len(rows[-1].text))], i
        x, _, w, _ = rows[-1].bbox
        assert sum(found[0].bbox[::2]) == x + w
        assert found[0].details["needs_review"] == (i >= 8)


def test_whitespace_and_independent_fields():
    line = TextBlock("密码:Test;QQX QQ号:23456 验证码:3456", (0, 0, 480, 32), 1)
    items, spans = detect_fields([line], "demo", [])
    assert [item.subtype for item in items] == ["password", "qq", "otp"]
    assert spans[0][0][1] == line.text.index(" ")
    line = TextBlock("口令:Demo|QQ:12345", (0, 0, 320, 24), 1)
    items, _ = detect_fields([line], "demo", [])
    assert len(items) == 1 and items[0].details["needs_review"]
    assert not detect_fields([TextBlock("口令:ab***cd", line.bbox, 1)], "demo", [])[0]


@pytest.mark.skipif(not service.exiftool_path(), reason="requires the local export runtime")
def test_password_suffix_is_black_in_the_actual_png(tmp_path, monkeypatch):
    """Inject exact OCR punctuation only on input. Use the real export and output probes."""
    monkeypatch.setattr(service, "SESSION", service.Session())
    for attr in ("OUTPUTS", "UPLOADS"):
        folder = tmp_path / attr
        folder.mkdir()
        monkeypatch.setattr(service, attr, folder)
    image = Image.new("RGB", (570, 350), "white")
    draw = ImageDraw.Draw(image)
    rows = []
    tails = []
    for i, value in enumerate((TOKENS[0], TOKENS[1], TOKENS[2], TOKENS[8])):
        x, y = 80, 20 + i * 80
        draw.text((x, y), value, fill="black", font_size=32)
        right = draw.textbbox((x, y), value, font_size=32)[2]
        rows.append(TextBlock("密码:" + value, (10, y, right - 10, 42), 1))
        tails.append((right-14, y, right, y+42))
    payload = BytesIO()
    image.save(payload, "PNG")
    with OfflineGuard():
        with monkeypatch.context() as patch:
            patch.setattr(ocr, "detect_text_blocks", lambda *args, **kwargs: rows)
            data = service.detect_upload(payload.getvalue())
        selected = [r["id"] for r in data["detections"] if r["subtype"] == "password"]
        assert len(selected) == len(rows)
        result = service.process(data["source_id"], selected, method="blur", analysis_id=data["analysis_id"])
        assert result["delivery"]["mode"] == "ready"
        assert all(r["method"] == "solid" for r in result["plan_regions"])
        with Image.open(result["output_path"]) as output:
            for box in tails:
                assert image.crop(box).convert("L").getextrema()[0] < 128
                assert output.crop(box).convert("L").getextrema() == (0, 0)
        service.cleanup_analysis(data["analysis_id"])
