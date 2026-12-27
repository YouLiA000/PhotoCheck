"""Synthetic, local-only field fixtures. No personal data or stored model output."""

from __future__ import annotations

import json
import random
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw, ImageFont

from app import delivery, selfcheck, service
from contract.validate_records import validate_records as validate_shared
from contract.masking import mask_for
from contract.risk_explain import label_of
from contract.risk_rules import detection_risk
from photocheck.contract import build_redaction_plan, validate_record, validate_records
from photocheck.core.redaction import expand_bbox
from photocheck.network_guard import OfflineGuard
from photocheck.detectors.a_engine.core.contract import Detection
from photocheck.detectors.a_engine.core.detect import ocr, qr
from photocheck.detectors.a_engine.core.detect.fields import detect_fields
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock
from photocheck.detectors.a_engine.core.detect.pipeline import analyze

CARD = "4" + "1" * 15
PHONE = "13" + "8" * 9
CODE = "".join(f"{i:02d}" for i in range(1, 9))
LINEAR = qr.QRHit(CODE, (16, 10, 420, 60), True, "CODE128")


def block(text, x=30, y=80, score=0.98):
    width = sum(10 if c.isascii() else 20 for c in text)
    return TextBlock(text, (x, y, width, 24), score)


CASES = {
    "contact_name": (["收件人：林小明", "寄件人顾小青", "姓名:宁安"],
                     ["林小明", "联系人:星河公司", "姓名:2026年"]),
    "postal_address": (["家庭地址：星河路9号", "公司地址:月明大厦6层", "门牌号:2-501"],
                       ["人民广场", "地址:2026年", "地址:请填写"]),
    "email": (["邮件:a+b@example.org", "回信demo＠example.com", "a.b@test.example"],
              ["https://example.org", "xx..yy@example.com", "abc@example"]),
    "wechat": (["微信号:demo_08", "微信ID:alpha-21", "微信：sam2026"],
               ["昵称:demo_08", "微信号:123456", "微信号:xyz"]),
    "qq": (["QQ号:23456", "qq号码:345678", "QQ：" + PHONE],
           ["群人数:23456人", "QQ:002345", "QQ群:567890"]),
    "bank_card": (["银行卡号:" + CARD, "信用卡号:" + " ".join([CARD[i:i+4] for i in range(0, 16, 4)]), CARD],
                  ["订单号:" + CARD, "银行卡:****4321", "付款金额:1234.56"]),
    "otp": (["验证码：４３２１", "短信验证码为 831056", "动态码:12345678"],
            ["取件码:4321", "验证码:1234秒", "验证码:2026-12-07"]),
    "password": (["登录密码：BlueSky27", "初始密码=Ex!4_", "口令:demo7"],
                 ["密码:********", "请输入登录密码", "密码：xy***1"]),
    "tracking": (["运单号:SF1234abcd", "快递单号:YT11111111", "物流单号:87654321"],
                 ["订单号:87654321", "运单号:abcdabcd", "运单号:1234"]),
    "barcode_text": ([CODE, CODE[:8] + " " + CODE[8:], "*" + CODE + "*"],
                     [CODE[:-1], CODE[::-1], "产品型号"]),
}


@pytest.mark.parametrize("kind", CASES)
def test_rule_matrix(kind):
    positive, negative = CASES[kind]
    for line in positive:
        row = block(line)
        found, _ = detect_fields([row], "demo", [LINEAR] if kind == "barcode_text" else [])
        assert [d.subtype for d in found] == [kind]
        record = found[0].to_dict()
        validate_record(record)
        assert validate_shared(record).ok
        assert Detection.from_dict(record) == found[0]
        assert record["details"]["masked_preview"] == "****"
        assert mask_for("text", kind, line) == "****"
        assert label_of(record) == service.FIELD_NAMES[kind]
        assert detection_risk("text", kind) == record["risk"]
        assert record["contract_version"] == "photocheck/v4.1"
        assert record["details"]["needs_review"] == (line == CARD)
        assert line not in json.dumps(record, ensure_ascii=False)
        x, y, w, h = found[0].bbox
        assert y == row.bbox[1] and h == row.bbox[3]
        assert row.bbox[0] <= x < x + w == row.bbox[0] + row.bbox[2]
    for line in negative:
        assert not detect_fields([block(line)], "demo", [LINEAR])[0]


def test_scoped_version_and_no_free_text():
    record = detect_fields([block("口令:demo7")], "demo", [])[0][0].to_dict()
    for invalid in [dict(record, contract_version="photocheck/v4"), dict(record, subtype="phone"),
                    dict(record, kind="qr"), dict(record, details={}),
                    *[dict(record, details={**record["details"], key: "bad"})
                      for key in ("raw_text", "basis", "masked_preview", "needs_review")]]:
        assert not validate_shared(invalid).ok
        with pytest.raises(ValueError):
            validate_record(invalid)
        with pytest.raises(ValueError):
            Detection.from_dict(invalid)


def test_label_geometry_and_address_stop_at_new_row_or_column():
    blocks = [block("收货地址:", 20, 10), block("示例路9号", 148, 10),
              block("2栋501室", 150, 45), block("金额:36元", 150, 80),
              block("3栋502室", 150, 115), block("4栋503室", 520, 45),
              block("验证码", 620, 90), block("4321", 620, 125, 0.58)]
    found, _ = detect_fields(blocks, "demo", [])
    assert [d.bbox for d in found] == [blocks[i].bbox for i in (1, 2, 7)]
    assert found[1].details["basis"] == "continuation"
    assert found[-1].details["needs_review"]
    for label in ("联系电话：", "移动电话", "联系地址：", "联系电话：" + PHONE):
        assert not detect_fields([block("收件人："), block(label, y=120)], "demo", [])[0]


def test_multiple_columns_same_mask_one_ocr(monkeypatch):
    lines = [block("姓名:宁安 电话:" + PHONE), block("QQ号:" + PHONE, 440),
             block("姓名:宁安 姓名:宁安", 50, 140), block("银行卡号:" + CARD[:-1] + "2", 50, 210)]
    calls = []

    def recognize(*args, **kwargs):
        calls.append(1)
        return lines

    monkeypatch.setattr(ocr, "detect_text_blocks", recognize)
    result = analyze(Image.new("RGB", (900, 300)), "demo", kinds=("text",))
    assert calls == [1] and not result.warnings
    types = [r["subtype"] for r in result.detections]
    assert types.count("contact_name") == 3 and types.count("phone") == types.count("qq") == 1
    assert next(r for r in result.detections if r["subtype"] == "bank_card")["details"]["needs_review"]
    first, other = [r for r in result.detections if r["subtype"] == "contact_name"][1:]
    chosen = {first["id"]}
    boxes = service._prepare_redaction_boxes([first, other], 900, 300, chosen)
    assert boxes[1]["bbox"] == other["bbox"] and boxes[0]["bbox"] != other["bbox"]
    service._check_retained_text(boxes, chosen, (900, 300))
    with pytest.raises(ValueError, match="第 1 项.*第 2 项"):
        service._check_retained_text([first, dict(other, bbox=first["bbox"])], chosen, (900, 300))


def test_never_link_distant_or_unrelated_codes():
    for hit in [qr.QRHit(CODE, LINEAR.bbox, True, "QRCODE"),
                qr.QRHit(CODE, (670, 10, 410, 60), True, "CODE128"),
                qr.QRHit(None, LINEAR.bbox, False, "LINEAR")]:
        assert not detect_fields([block(CODE)], "demo", [hit])[0]


def _bars(pattern):
    image = Image.new("RGB", (len(pattern) * 3 + 90, 150), "white")
    draw = ImageDraw.Draw(image)
    for i, bit in enumerate(pattern):
        if bit == "1":
            draw.rectangle((45 + i * 3, 20, 47 + i * 3, 129), fill="black")
    return image


def _code39():
    # Star, A, B, C, star. Each character alternates bars and spaces.
    return _bars("0".join("".join(("1" if i % 2 == 0 else "0") * (3 if bit == "1" else 1)
                                   for i, bit in enumerate(f"{mask:09b}"))
                          for mask in (0x094, 0x109, 0x049, 0x148, 0x094)))


def _ean():
    # Synthetic EAN-13 starting with 4, eleven zeros, check digit 6.
    left = "0001101"
    right = left.translate(str.maketrans("01", "10"))
    first = "".join(left if c == "L" else right[::-1] for c in "LGLLGG")
    return _bars("101" + first + "01010" + right * 5 + "1010000" + "101")


@pytest.mark.skipif(not qr.pyzbar_available(), reason="requires linear decoder")
def test_three_linear_formats_rotation_adjacent_qr():
    import qrcode

    selfcheck.check_barcode()
    for make, kind in [(selfcheck.barcode_probe, "CODE128"), (_code39, "CODE39"), (_ean, "EAN13")]:
        for angle in (0, 90, 180):
            hits = qr.detect_qr(make().rotate(angle, expand=True))
            assert [(h.symbology, h.decodable) for h in hits] == [(kind, True)]
    image = Image.new("RGB", (1160, 370), "white")
    image.paste(selfcheck.barcode_probe())
    image.paste(_code39(), (485, 0))
    image.paste(qrcode.make("demo").convert("RGB"), (865, 0))
    assert sorted(h.symbology for h in qr.detect_qr(image)) == ["CODE128", "CODE39", "QRCODE"]


def test_glare_and_regular_stripes_without_linear_decoder(monkeypatch):
    monkeypatch.setattr(qr, "pyzbar_available", lambda: False)
    assert not qr.detect_qr(_bars("10" * 46))
    decoration = Image.new("RGB", (950, 150), "white")
    draw = ImageDraw.Draw(decoration)
    rng = random.Random(1)
    x = 50
    while x < 890:
        end = x + rng.randint(2, 7)
        draw.rectangle((x, 20, end, 120), fill="black")
        x = end + rng.randint(3, 9)
    assert not qr.detect_qr(decoration)
    image = selfcheck.barcode_probe()
    ImageDraw.Draw(image).rectangle((200, 0, 222, 135), fill="white")
    hits = qr.detect_qr(image)
    assert len(hits) == 1 and hits[0].payload is None
    item = service._public_detection(qr.build_detections(hits, "demo")[0].to_dict())
    assert item["subtype"] == "qr_code" and not item["decodable"] and item["needs_review"]


def test_secret_methods_and_residual_block():
    image = {"contract_version": "photocheck/v4", "record_type": "ImageDescriptor", "image_id": "demo",
             "width": 960, "height": 600, "orientation": "exif_transposed", "coordinate_space": "top_left_pixels"}
    rows = [block(CASES[k][0][0], y=60 * (i + 1)) for i, k in enumerate(("bank_card", "password", "otp"))]
    findings = [d.to_dict() for d in detect_fields(rows, "demo", [])[0]]
    decisions = [{"record_type": "Decision", "contract_version": "photocheck/v4",
                  "finding_id": d["id"], "revision": 1, "action": "redact"} for d in findings]
    plan = build_redaction_plan(image, findings, decisions, revision=1,
                                method_by_finding={d["id"]: "blur" for d in findings})
    assert [item["method"] for item in plan["items"]] == ["solid"] * 3
    records = [image, *findings, *decisions, plan]
    assert validate_shared(records).ok
    plan["items"][1]["method"] = "mosaic"
    assert not validate_shared(records).ok
    with pytest.raises(ValueError, match="solid"):
        validate_records(records)
    report = {
        "plan_revision": 1, "region_state": "passed", "plan_regions": plan["items"],
        "checks": [{"region_id": i["id"], "status": "passed"} for i in plan["items"]],
        "full_recheck": {"image_id": "demo", "detections": findings, "unplanned": findings,
                         "warnings": [], "retained_count": 0, "unplanned_count": len(findings)},
        "qr_probe_status": "completed", "undecoded_qr": [], "exiftool": True,
        "metadata": {"status": "verified", "source": [], "output": []}, "decisions": {"retain": 0},
        "warnings": [],
    }
    outcome = delivery.decide(report, "demo", {"image_id": "demo", "plan_revision": 1})
    assert outcome["delivery"]["mode"] == "blocked"
    assert outcome["disposal_state"] == "failed"
    assert len(outcome["delivery"]["reasons"]) == 1 and "敏感字段" in outcome["delivery"]["reasons"][0]


FONT = Path("C:/Windows/Fonts/msyh.ttc")


def mixed_page():
    image = Image.new("RGB", (1300, 900), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(FONT), 36)
    values = ["林小明", "示例市测试路２０号", "３栋２单元６０２室", "wx_demo08", "256987",
              "demo@example.com", CARD, "831056", "BlueSky27", "SF12345678"]
    labels = ["收件人", "收货地址", "", "微信号", "QQ号", "邮箱", "银行卡号", "验证码", "登录密码", "运单号"]
    ink = []
    for i, (label, value) in enumerate(zip(labels, values)):
        prefix = label + "：" if label else ""
        y = 25 + 75 * i
        draw.text((40, y), prefix + value, fill="black", font=font)
        ink.append((round(40 + draw.textlength(prefix, font=font)), y, 730, y + 58))
    for i, text in enumerate(["寄件人：顾小青", "公司地址：星河路9号", "金额：26.80元", "日期：2026年9月", "明天见，路上小心"]):
        draw.text((785, 25 + 75 * i), text, fill="black", font=font)
    image.paste(selfcheck.barcode_probe(), (770, 430))
    draw.text((825, 560), CODE, fill="black", font=font)
    return image, ink, [*values, "顾小青", "星河路9号", CODE]


@pytest.mark.skipif(not FONT.is_file() or not qr.pyzbar_available() or not service.exiftool_path(),
                    reason="Windows app runtime and CJK font required")
def test_mixed_export_round_trip(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)
    source, ink, secrets = mixed_page()
    buf = BytesIO()
    source.save(buf, "PNG")
    with OfflineGuard():
        data = service.detect_upload(buf.getvalue())
        key = data["analysis_id"]
        rows = [r for r in data["detections"] if r["bbox"]]
        assert not data["warnings"] and len(rows) == 14
        assert {d["subtype"] for d in rows} == set(CASES) | {"qr_code"}
        left = [d for d in rows if d["bbox"][0] < 760]
        assert len(left) == 10
        request = None
        for selected in [left, rows]:
            result = service.process(data["source_id"], [d["id"] for d in selected], analysis_id=key)
            assert result["delivery"]["mode"] == ("confirm" if selected is left else "ready")
            assert not result["full_recheck"]["unplanned"]
            assert all(r["reason"] == "retained" for r in result["residuals"])
            assert len(result["residuals"]) == len(rows) - len(selected)
            if request:
                with pytest.raises(ValueError, match="已过期"):
                    service.SESSION.read_export(request, "preview")
            request = dict(analysis_id=key, export_id=result["export_id"], revision=result["plan_revision"],
                           sha256=result["export"]["sha256"], confirmed=True)
            _, raw = service.SESSION.read_export(request, "download")
            _, preview = service.SESSION.read_export(request, "preview")
            _, report = service.SESSION.read_export(request, "json")
            _, text = service.SESSION.read_export(request, "txt")
            assert json.loads(report)["fields"] == result["fields"]
            assert text.decode().count("原图位置") == 14
            assert sum(row["action"] == "redact" for row in result["fields"]) == len(selected)
            combined = json.dumps([data, result], ensure_ascii=False) + report.decode() + text.decode()
            captured = capsys.readouterr()
            assert not any(v in combined + captured.out + captured.err for v in secrets)
            archive = BytesIO()
            service.write_batch_zip([request], archive)
            with ZipFile(archive) as bundle:
                assert bundle.namelist() == ["photo-01.png"] and bundle.read("photo-01.png") == raw
            with Image.open(BytesIO(raw)) as output, Image.open(BytesIO(preview)) as view:
                assert view.size == output.size == source.size
                for region in result["plan_regions"]:
                    x, y, w, h = expand_bbox(region["bbox"], source.size)
                    assert output.crop((x, y, x+w, y+h)).convert("L").getbbox() is None
                    assert view.getpixel((x + w // 2, y + h // 2))[0] < 12
                # Measure against the rendered glyphs, independently of the predicted boxes.
                for index, box in enumerate(ink):
                    before, after = source.crop(box).convert("L"), output.crop(box).convert("L")
                    assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata())), index
                unchanged = (750, 0, 1300, 900) if selected is left else (750, 172, 1300, 424)
                assert source.crop(unchanged).tobytes() == output.crop(unchanged).tobytes()
        assert service.resolve_source(data["source_id"]).read_bytes() == buf.getvalue()
        service.cleanup_analysis(key)
