"""Synthetic, two-column referral and insurance slip through the actual OCR and export stack."""

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw, ImageFont

from app import selfcheck, service
from photocheck.detectors.a_engine.core.contract import CARE_NUMBERS, CARE_RISK
from photocheck.detectors.a_engine.core.detect import qr
from photocheck.network_guard import OfflineGuard

FONT = Path("C:/Windows/Fonts/msyh.ttc")
POLICY = "BX71289346"


def care_page(policy=POLICY):
    image = Image.new("RGB", (1450, 930), "white")
    pen = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(FONT), 38)
    primary = [
        ("患者姓名", "林小明"), ("病历号", "BL732498"), ("就诊号", "JZ924387"),
        ("社保卡号", "SB9246801"), ("医保号", "YB7931256"), ("投保人", "许雨晴"),
        ("被保险人", "苏晓"), ("保单号", policy),
    ]
    boxes = []
    for i, (label, value) in enumerate(primary):
        y = 30 + 91 * i
        prefix = label + "："
        pen.text((42, y), prefix + value, font=font, fill="black")
        boxes.append((round(42 + pen.textlength(prefix, font=font)), y, 675, y + 60))
    for i, line in enumerate(["科室：内科", "费用：125.50元", "检查日期：2026年12月",
                              "药品规格：250mg", "检验结果：5.20 mmol/L",
                              "保单号：" + policy, policy]):
        pen.text((785, 30 + 91 * i), line, font=font, fill="black")
    image.paste(selfcheck.barcode_probe(), (765, 725))
    return image, boxes, [v for _, v in primary]


@pytest.mark.skipif(not FONT.is_file() or not service.exiftool_path() or not qr.pyzbar_available(),
                    reason="Windows application runtime with CJK font required")
def test_care_export_and_retained_pixels(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    source, boxes, values = care_page()
    buffer = BytesIO()
    source.save(buffer, "PNG")
    with OfflineGuard():
        data = service.detect_upload(buffer.getvalue())
        rows = [item for item in data["detections"] if item["bbox"]]
        assert not data["warnings"] and len(rows) == 11
        assert {item["subtype"] for item in rows} == set(CARE_RISK) | {"qr_code"}
        copies = [r for r in rows if r["subtype"] == "policy_number"]
        assert len(copies) == 3 and sum(r["basis"] == "repeat" for r in copies) == 1
        assert all(r["masked_preview"] == "****" for r in rows if r["kind"] == "text")
        initial = [r for r in rows if not r["needs_review"]]
        assert len(initial) == 10
        for selected in (initial, rows):
            result = service.process(data["source_id"], [r["id"] for r in selected],
                                     analysis_id=data["analysis_id"], method="solid" if selected is initial else "mosaic")
            assert not result["full_recheck"]["unplanned"] and not result["warnings"]
            assert result["delivery"]["mode"] == ("confirm" if selected is initial else "ready")
            assert result["decisions"] == {"redact": len(selected), "retain": len(rows) - len(selected)}
            request = dict(analysis_id=data["analysis_id"], export_id=result["export_id"],
                           revision=result["plan_revision"], sha256=result["export"]["sha256"], confirmed=True)
            _, raw = service.SESSION.read_export(request, "download")
            _, preview = service.SESSION.read_export(request, "preview")
            _, report = service.SESSION.read_export(request, "json")
            _, text = service.SESSION.read_export(request, "txt")
            assert json.loads(report)["fields"] == result["fields"]
            assert len(result["fields"]) == text.decode().count("原图位置") == 11
            captured = capsys.readouterr()
            public = (json.dumps([data, result], ensure_ascii=False) + report.decode() + text.decode()
                      + captured.out + captured.err)
            assert not any(value in public for value in values)
            archive = BytesIO()
            service.write_batch_zip([request], archive)
            with ZipFile(archive) as zipped:
                assert zipped.namelist() == ["photo-01.png"] and zipped.read("photo-01.png") == raw
            with Image.open(BytesIO(raw)) as output, Image.open(BytesIO(preview)) as view:
                assert view.size == output.size == source.size
                for index, box in enumerate(boxes):
                    if selected is rows and index in (0, 5, 6):
                        continue  # Names follow the requested mosaic method.
                    before, after = source.crop(box).convert("L"), output.crop(box).convert("L")
                    assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata())), index
                for item in selected:
                    if item["subtype"] in CARE_NUMBERS:
                        x, y, w, h = item["bbox"]
                        assert view.getpixel((x + w//2, y + h//2))[0] < 12
                # The second labelled copy must be solid even when requesting mosaic.
                right = (950, 485, 1330, 545)
                before, after = source.crop(right).convert("L"), output.crop(right).convert("L")
                assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata()))
                controls = (720, 0, 1450, 455)
                assert source.crop(controls).tobytes() == output.crop(controls).tobytes()
                repeat = (745, 570, 1250, 650)
                before, after = source.crop(repeat), output.crop(repeat)
                if selected is initial:
                    assert before.tobytes() == after.tobytes()
                else:
                    assert not any(a < 128 and b != 0 for a, b in
                                   zip(before.convert("L").getdata(), after.convert("L").getdata()))
        assert service.resolve_source(data["source_id"]).read_bytes() == buffer.getvalue()
        service.cleanup_analysis(data["analysis_id"])
