"""Optional real OCR checks on generated pages. No photos, exports or OCR dumps kept."""

from io import BytesIO

import numpy as np
import pytest
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from app import service
from app.tests.test_care_export import FONT
from app.tests.test_recognition_accuracy import ID, PHONE
from photocheck.detectors.a_engine.core.detect import ocr
from photocheck.detectors.a_engine.core.detect.pipeline import analyze
from photocheck.network_guard import OfflineGuard

pytestmark = pytest.mark.skipif(not FONT.is_file(), reason="uses the Windows reference font")


def form(size=36, paper=255, ink=0):
    font = ImageFont.truetype(str(FONT), size)
    page = Image.new("L", (1080, 600), paper)
    pen = ImageDraw.Draw(page)
    for i, text in enumerate(["收件人：林小明", "手机：" + PHONE, "家庭地址：星河市青云区朝阳路26号",
                              "保单号：BX71289346", "邮箱：sample@example.test", "运单号：YT567812349",
                              "验证码：832167"]):
        pen.text((30, 14 + 80 * i), text, font=font, fill=ink)
    return page.convert("RGB")


def glare():
    image = np.asarray(form()).astype(float)
    strength = np.linspace(0.02, 0.99, image.shape[1])[None, :, None] ** 0.24
    return Image.fromarray((image * (1 - strength) + 255 * strength).astype("uint8"))


def texture():
    noise = np.random.default_rng(41).normal(0, 12, (600, 1080, 1))
    return Image.fromarray(np.clip(np.asarray(form(25, 221, 110)) + noise, 0, 255).astype("uint8"))


@pytest.mark.parametrize("generate", [
    form,
    pytest.param(lambda: form().rotate(11, expand=True, resample=Image.Resampling.BICUBIC,
                                      fillcolor="white"), id="angle"),
    pytest.param(lambda: form(15), id="small"),
    pytest.param(lambda: form(28, 255, 251), id="pale"),
    pytest.param(lambda: form().resize((530, 300)).filter(ImageFilter.GaussianBlur(0.7)), id="blur"),
    glare, texture,
])
def test_form_categories(generate):
    with OfflineGuard():
        result = analyze(generate(), "demo", kinds=("text",))
    assert not result.warnings
    assert sorted(d["subtype"] for d in result.detections) == [
        "contact_name", "email", "otp", "phone", "policy_number", "postal_address", "tracking",
    ]


@pytest.fixture
def export_session(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    with OfflineGuard():
        try:
            yield
        finally:
            service.SESSION.clear()


def assert_solid(source, output, box):
    """Check all pixels between the outermost strokes, including white space."""
    before = np.asarray(source.crop(box).convert("L"))
    after = np.asarray(output.crop(box).convert("L"))
    ys, xs = np.where(before < 128)
    assert xs.size
    assert not after[ys.min():ys.max() + 1, xs.min():xs.max() + 1].any(), box


def test_split_phone_export(export_session, monkeypatch):
    other = PHONE[:-1] + "7"
    split = [PHONE[:3], PHONE[3:7], PHONE[7:]]
    source = Image.new("RGB", (800, 480), "white")
    pen = ImageDraw.Draw(source)
    font = ImageFont.truetype(str(FONT), 40)
    cells, regions = [], []
    for i, line in enumerate([[other, *split], [*split, other], [PHONE + "·", other],
                              [PHONE, "-" + other], [PHONE, "·", other], split]):
        x, y = 40, 10 + 76 * i
        for part in line:
            pen.text((x, y), part, font=font, fill="black")
            width = round(pen.textlength(part, font=font))
            cells.append(ocr.TextBlock(part, (x, y, width, 60), 0.99))
            digits = part.strip("·-")
            if digits:
                left = x + round(pen.textlength(part[:part.index(digits)], font=font))
                regions.append((left, y, left + round(pen.textlength(digits, font=font)), y + 60))
            x += width + 3
    data = BytesIO()
    source.save(data, "PNG")
    # Control the initial cell boundaries only. Recheck the export with real OCR.
    with monkeypatch.context() as patch:
        patch.setattr(ocr, "detect_text_blocks", lambda image, cfg: ocr._merge_same_line(cells, cfg))
        analysis = service.detect_upload(data.getvalue())
    rows = [r for r in analysis["detections"] if r.get("bbox")]
    assert [r["subtype"] for r in rows] == ["phone"] * 11
    result = service.process(analysis["source_id"], [r["id"] for r in rows],
                             analysis_id=analysis["analysis_id"], method="solid")
    assert result["delivery"]["mode"] == "ready"
    with Image.open(result["output_path"]) as output:
        for box in regions:
            assert_solid(source, output, box)


def test_default_plate_export_beside_retained_address(export_session, monkeypatch):
    """Measure actual plate strokes independently of the OCR boxes in both orders."""
    source = Image.new("RGB", (800, 460), "white")
    pen = ImageDraw.Draw(source)
    font = ImageFont.truetype(str(FONT), 40)
    address, plate = "星河市青云路28号", "沪B12345"
    cells, plates, addresses = [], [], []
    for i, (first, last) in enumerate([(address, plate), (plate, address)] * 2):
        x, y = 50, 20 + 110 * i
        split = i >= 2
        w, v = [round(pen.textlength(text, font=font)) for text in (first, last)]
        right = x + w + (3 if split else round(pen.textlength(" ", font=font)))
        pen.text((x, y), first, font=font, fill="black")
        pen.text((right, y), last, font=font, fill="black")
        if split:
            cells.extend([ocr.TextBlock(first, (x, y, w, 56), 0.98),
                          ocr.TextBlock(last, (right, y, v, 56), 0.98)])
        else:
            cells.append(ocr.TextBlock(first + " " + last, (x, y, right + v - x, 56), 0.98))
        for text, left, width in [(first, x, w), (last, right, v)]:
            if text == plate:
                plates.append((left, y, left + width, y + 56))
            else:
                # The normal safety margin can touch the nearest edge of a 3px gap.
                addresses.append((left + 12, y, left + width - 12, y + 56))
    data = BytesIO()
    source.save(data, "PNG")
    with monkeypatch.context() as patch:
        patch.setattr(ocr, "detect_text_blocks", lambda image, cfg: ocr._merge_same_line(cells, cfg))
        analysis = service.detect_upload(data.getvalue())
    rows = [r for r in analysis["detections"] if r.get("bbox")]
    chosen = [r for r in rows if not r["needs_review"]]
    assert [r["subtype"] for r in chosen] == ["license_plate"] * 4
    assert [r["subtype"] for r in rows if r["needs_review"]] == ["postal_address"] * 4
    result = service.process(analysis["source_id"], [r["id"] for r in chosen],
                             analysis_id=analysis["analysis_id"], method="solid")
    assert result["delivery"]["mode"] == "confirm"
    with Image.open(result["output_path"]) as output:
        for box in plates:
            assert_solid(source, output, box)
        for box in addresses:
            assert source.crop(box).tobytes() == output.crop(box).convert("RGB").tobytes()


def test_real_contact_and_phone_selections(export_session):
    """Measure the printed glyphs independently of OCR and the predicted boxes."""
    source = Image.new("RGB", (910, 360), "white")
    pen = ImageDraw.Draw(source)
    font = ImageFont.truetype(str(FONT), 46)
    regions = []
    for y, kind, contact in [(55, "contact_name", "顾宁"), (195, "postal_address", "青云路28号")]:
        label = "，" + contact
        pen.text((60, y), label + " " + PHONE, font=font, fill="black")
        left = 60 + round(pen.textlength("，", font=font))
        end = 60 + round(pen.textlength(label, font=font))
        phone = 60 + round(pen.textlength(label + " ", font=font))
        regions.extend([(kind, (left, y, end, y + 65)), ("phone", (phone, y, 900, y + 65))])
    data = BytesIO()
    source.save(data, "PNG")
    analysis = service.detect_upload(data.getvalue())
    rows = [r for r in analysis["detections"] if r.get("bbox")]
    assert sorted(r["subtype"] for r in rows) == ["contact_name", "phone", "phone", "postal_address"]
    for choice in ("contact_name", "postal_address", "phone", "all"):
        selected = [r["id"] for r in rows if choice in (r["subtype"], "all")]
        result = service.process(analysis["source_id"], selected,
                                 analysis_id=analysis["analysis_id"], method="solid")
        assert result["delivery"]["mode"] == ("ready" if choice == "all" else "confirm")
        with Image.open(result["output_path"]) as output:
            for kind, box in regions:
                if choice in (kind, "all"):
                    assert_solid(source, output, box)
                else:
                    assert source.crop(box).tobytes() == output.crop(box).convert("RGB").tobytes(), (choice, box)


def test_repeated_digits_export(export_session):
    source = Image.new("RGB", (1250, 875), "white")
    pen = ImageDraw.Draw(source)
    font = ImageFont.truetype(str(FONT), 40)
    boxes = []
    for label, value in [("保单号：", "BX" + PHONE + "AZ"), ("病历号：", "KA" + ID + "JL"),
                         ("保单号：", PHONE), ("社保号：", ID)]:
        for prefix in (label, ""):
            x, y = 52, 14 + len(boxes) * 104
            pen.text((x, y), prefix + value, font=font, fill="black")
            _, top, right, bottom = pen.textbbox((x, y), prefix + value, font=font)
            boxes.append((x + round(pen.textlength(prefix, font=font)), top, right, bottom))
    data = BytesIO()
    source.save(data, "PNG")
    analysis = service.detect_upload(data.getvalue())
    rows = sorted((r for r in analysis["detections"] if r.get("bbox")), key=lambda r: r["bbox"][1])
    assert len(rows) == 8
    assert [r["subtype"] for r in rows[1::2]] == ["policy_number", "medical_record", "phone", "idcard"]
    result = service.process(analysis["source_id"], [r["id"] for r in rows],
                             analysis_id=analysis["analysis_id"], method="solid")
    assert not result["full_recheck"]["unplanned"]
    assert result["delivery"]["mode"] == "ready"
    with Image.open(result["output_path"]) as output:
        for box in boxes:
            assert_solid(source, output, box)
    assert service.resolve_source(analysis["source_id"]).read_bytes() == data.getvalue()
