"""Only synthetic values. Keep model checks separate from OCR rule fixtures."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image, ImageDraw, ImageFont

from app import delivery, selfcheck, service
from contract.risk_explain import label_of
from contract.risk_rules import detection_risk
from contract.validate_records import SOLID_FIELDS as SHARED_SOLID
from contract.validate_records import _SchemaChecker, load_schema
from contract.validate_records import validate_records as validate_shared
from photocheck.contract import build_redaction_plan, validate_record, validate_records
from photocheck.contract.field_policy import SOLID_FIELDS
from photocheck.contract.masking import mask_for
from photocheck.detectors.a_engine.core.contract import TRAVEL_RISK, Detection
from photocheck.detectors.a_engine.core.detect import ocr, qr
from photocheck.detectors.a_engine.core.detect.fields import detect_fields
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock
from photocheck.detectors.a_engine.core.detect.pipeline import analyze
from photocheck.network_guard import OfflineGuard

TICKET = "765" + "12345" + "67890"
LICENCE = "8" * 12
LONG_ID = "9" * 17 + "X"
ORDER = "TRV" + "92345678"
CASES = {
    "passenger_name": (["乘车人：苏晓", "旅客姓名:林小明", "PASSENGER NAME: LIN/MEI", "PAX: Ana Test"],
                       ["NAME: ANA TEST", "乘客须知", "乘车人：请填写", "乘客：123"]),
    "ticket_number": (["电子客票号：" + TICKET, "车票号：K0023456", "E-TICKET NO: 765-" + TICKET[3:],
                       "Ticket Number: A987654321"],
                      ["发票号:" + TICKET, "航班号:MU1234", "票号:2026-12-27", "车次:G1234"]),
    "travel_order": (["火车票 订单号：" + ORDER, "酒店订单号:ABC123456", "FLIGHT ORDER ID: TRP12345",
                      "购票订单编号：T1234567"],
                     ["订单号:" + ORDER, "支付订单号:TRP12345", "票价:125.50", "订单号:20261227"]),
    "booking_ref": (["PNR: K8D2P7", "订座编号:AG3L7Y", "Booking Ref: QWRTYU", "预订代码：AB123C"],
                    ["PNR:123456", "PNR:AB12", "PNR:ABC12345", "登机口:A12345"]),
    "passport": (["护照号:EA2345678", "Passport No. E12345678", "护照号码：Ｇ２３４５６７８９", "PASSPORT #: 12345678"],
                 ["EA2345678", "护照号:E1234", "护照号:E123456789", "护照号:20261227"]),
    "driver_license": (["驾驶证号：" + LONG_ID, "驾照号:" + LICENCE, "驾驶证号码:" + "7" * 15,
                        "Driver's License No: " + LICENCE],
                       [LICENCE, "驾驶证号:2026", "证件号:" + LICENCE, "驾照号:" + "6" * 19]),
    "student_id": (["学号：S20345267", "STUDENT ID: 20260896", "学生学号:abc12345", "Student No. 998866"],
                   ["学生姓名:99", "学号:****5678", "学号:20261227", "班级:202601"]),
    "license_plate": (["沪B12345", "车牌号：粤AD12345", "京A·12345F", "苏 B 23J56"],
                      ["AB12345", "粤I12345", "川A123456", "鲁AABCDE"]),
    "room_number": (["房间号:1208", "客房号：A-103", "Room No: 215", "入住房间：09"],
                    ["楼层:12层", "房号:2026-10-28", "座位号:12A", "房号：12层"]),
}


def block(text, x=25, y=20, score=0.99):
    return TextBlock(text, (x, y, sum(10 if c.isascii() else 20 for c in text), 26), score)


@pytest.mark.parametrize("kind", CASES)
def test_positive_negative_evidence_and_boundaries(kind):
    assert set(CASES) == set(TRAVEL_RISK)
    checker = _SchemaChecker(load_schema())
    positive, negative = CASES[kind]
    for index, line in enumerate(positive):
        row = block(line)
        found, _ = detect_fields([row], "demo", [])
        assert [d.subtype for d in found] == [kind], index
        record = found[0].to_dict()
        assert record["contract_version"] == "photocheck/v4.2"
        assert record["details"] == {"basis": "format" if kind == "license_plate" else "label",
                                     "masked_preview": "****", "needs_review": False}
        assert mask_for("text", kind, line) == "****"
        assert label_of(record) == service.FIELD_NAMES[kind]
        assert detection_risk("text", kind) == found[0].risk
        assert sum(found[0].bbox[::2]) == sum(row.bbox[::2])
        assert found[0].bbox[1::2] == row.bbox[1::2]
        assert not checker.validate(record) and validate_shared(record).ok
        validate_record(record)
        assert Detection.from_dict(record) == found[0]
        for invalid in (dict(record, contract_version="photocheck/v4.1"),
                        dict(record, contract_version="photocheck/v4"), dict(record, subtype="otp"),
                        dict(record, details=dict(record["details"], masked_preview="bad")),
                        dict(record, details=dict(record["details"], payload="bad"))):
            assert checker.validate(invalid) and not validate_shared(invalid).ok
            with pytest.raises(ValueError):
                validate_record(invalid)
            with pytest.raises(ValueError):
                Detection.from_dict(invalid)
    for index, line in enumerate(negative):
        assert not detect_fields([block(line)], "demo", [])[0], index


def test_multiple_passengers_orders_rooms_and_plates():
    lines = [block("乘客:宁安 乘车人:顾小青"), block("订单号:" + ORDER + " 订单号:" + ORDER, y=65),
             block("房间号:122、123，125", y=110), block("沪B12345 粤AD12345", y=155)]
    items, _ = detect_fields(lines, "demo", [])
    assert [d.subtype for d in items] == (["passenger_name"]*2 + ["travel_order"]*2
                                         + ["room_number"]*3 + ["license_plate"]*2)
    assert len({d.bbox for d in items}) == len({d.id for d in items}) == 9
    selected = {items[i].id for i in (0, 2, 4, 7)}
    prepared = service._prepare_redaction_boxes([d.to_dict() for d in items], 950, 260, selected)
    service._check_retained_text(prepared, selected, (950, 260))
    for d, adj in zip(items, prepared):
        if d.id not in selected:
            assert list(d.bbox) == adj["bbox"]


def test_neighbor_context_and_low_confidence():
    rows = [block("BOARDING PASS"), block("NAME", y=65), block("LIN/MEI", 110, 65),
            block("Order No:", y=110), block(ORDER, 150, 110, 0.67),
            block("订单号:" + ORDER, 730, 110), block("订单号:" + ORDER, 25, 800),
            block("护照号码", 730, 200), block("EA2345678", 730, 245)]
    items, _ = detect_fields(rows, "demo", [])
    assert [d.bbox for d in items] == [rows[j].bbox for j in (2, 4, 8)]
    assert [d.details["needs_review"] for d in items] == [False, True, False]
    embedded, _ = detect_fields([block("PNR: X3QQ5A")], "demo", [])
    assert [d.subtype for d in embedded] == ["booking_ref"]


def test_driver_licence_suppresses_only_overlapping_id(monkeypatch):
    labelled = block("驾驶证号:" + LONG_ID)
    lines = [labelled, block(LONG_ID, 115), block("身份证号:" + LONG_ID, y=90)]
    monkeypatch.setattr(ocr, "detect_text_blocks", lambda *args, **kwargs: lines)
    result = analyze(Image.new("RGB", (800, 200)), "demo", kinds=("text",))
    assert not result.warnings
    assert [d["subtype"] for d in result.detections] == ["driver_license", "idcard"]


def test_solid_plan_and_recheck_gate():
    assert SHARED_SOLID == SOLID_FIELDS
    rows = [block(examples[0][0], y=15+55*i) for i, examples in enumerate(CASES.values())]
    items = [d.to_dict() for d in detect_fields(rows, "demo", [])[0]]
    assert len(items) == len(CASES)
    image = {"contract_version": "photocheck/v4", "record_type": "ImageDescriptor", "image_id": "demo",
             "width": 960, "height": 600, "orientation": "exif_transposed", "coordinate_space": "top_left_pixels"}
    decisions = [{"record_type": "Decision", "contract_version": "photocheck/v4",
                  "finding_id": d["id"], "revision": 1, "action": "redact"} for d in items]
    plan = build_redaction_plan(image, items, decisions, revision=1,
                                method_by_finding={d["id"]: "blur" for d in items})
    records = [image, *items, *decisions, plan]
    assert validate_shared(records).ok
    for item, region in zip(items, plan["items"]):
        if item["subtype"] in SOLID_FIELDS:
            assert region["method"] == "solid"
            region["method"] = "mosaic"
            assert not validate_shared(records).ok
            with pytest.raises(ValueError, match="solid"):
                validate_records(records)
            region["method"] = "solid"
        else:
            assert region["method"] == "blur"
    report = {
        "plan_revision": 1, "region_state": "passed", "plan_regions": plan["items"],
        "checks": [{"region_id": i["id"], "status": "passed"} for i in plan["items"]],
        "full_recheck": {"image_id": "demo", "detections": items, "unplanned": items,
                         "warnings": [], "retained_count": 0, "unplanned_count": len(items)},
        "qr_probe_status": "completed", "undecoded_qr": [], "exiftool": True,
        "metadata": {"status": "verified", "source": [], "output": []}, "decisions": {"retain": 0},
        "warnings": [],
    }
    outcome = delivery.decide(report, "demo", {"image_id": "demo", "plan_revision": 1})
    assert outcome["delivery"]["mode"] == "blocked"
    assert outcome["disposal_state"] == "failed"
    assert len(outcome["delivery"]["reasons"]) == 1 and "敏感字段" in outcome["delivery"]["reasons"][0]


FONT = Path("C:/Windows/Fonts/msyh.ttc")


def travel_page():
    """A boarding pass, separate document fields and an unrelated itinerary column."""
    image = Image.new("RGB", (1480, 1030), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype(str(FONT), 36)
    left = [("乘客姓名", "林小明"), ("电子客票号", TICKET), ("订单号", ORDER), ("订座编号", "K8D2P7"),
            ("护照号", "EA2345678"), ("驾驶证号", LICENCE), ("学号", "S20345267"),
            ("车牌号", "沪B12345"), ("房间号", "1208"), ("登录密码", "Safe;QQabc7")]
    right = ["PASSENGER: LIN/MEI", "航班号：MU5123", "出发时间：09:30", "车次：G1281",
             "日期：2026年12月", "入住日期：12月27日", "金额：860元", "车牌号：粤AD12345", "房间号：1210"]
    boxes = []
    for i, (label, value) in enumerate(left):
        y = 22 + 80 * i
        prefix = label + "："
        draw.text((40, y), prefix + value, font=font, fill="black")
        boxes.append((round(40 + draw.textlength(prefix, font=font)), y, 700, y + 56))
    for i, value in enumerate(["座位号：18A", "票价：88.00元"]):
        draw.text((40, 822 + 80 * i), value, font=font, fill="black")
    for i, value in enumerate(right):
        draw.text((800, 22 + 80 * i), value, font=font, fill="black")
    image.paste(selfcheck.barcode_probe(), (780, 800))
    return image, boxes, [value for _, value in left] + ["LIN/MEI", "粤AD12345", "1210"]


@pytest.mark.skipif(not FONT.is_file() or not service.exiftool_path() or not qr.pyzbar_available(),
                    reason="Windows application runtime with CJK font required")
def test_real_travel_image_and_export(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    source, boxes, values = travel_page()
    buffer = BytesIO()
    source.save(buffer, "PNG")
    with OfflineGuard():
        data = service.detect_upload(buffer.getvalue())
        rows = [d for d in data["detections"] if d["bbox"]]
        assert not data["warnings"] and len(rows) == 14
        assert {d["subtype"] for d in rows} == set(CASES) | {"password", "qr_code"}
        left = [d for d in rows if d["bbox"][0] < 740]
        assert len(left) == len(boxes)
        for selected in (left, rows):
            result = service.process(data["source_id"], [d["id"] for d in selected], analysis_id=data["analysis_id"])
            assert not result["full_recheck"]["unplanned"] and not result["warnings"]
            assert result["delivery"]["mode"] == ("confirm" if selected is left else "ready")
            assert result["decisions"] == {"redact": len(selected), "retain": len(rows)-len(selected)}
            request = dict(analysis_id=data["analysis_id"], export_id=result["export_id"],
                           revision=result["plan_revision"], sha256=result["export"]["sha256"], confirmed=True)
            _, raw = service.SESSION.read_export(request, "download")
            _, preview = service.SESSION.read_export(request, "preview")
            _, report = service.SESSION.read_export(request, "json")
            _, text = service.SESSION.read_export(request, "txt")
            assert json.loads(report)["fields"] == result["fields"]
            assert len(result["fields"]) == text.decode().count("原图位置") == 14
            captured = capsys.readouterr()
            public = (json.dumps([data, result], ensure_ascii=False) + report.decode() + text.decode()
                      + captured.out + captured.err)
            # Four-digit room numbers can occur by chance in timestamps and hashes.
            assert not any(value in public for value in values if not value.isdigit() or len(value) > 4)
            for item in rows:
                if item["kind"] == "text":
                    assert item["masked_preview"] == "****"
            archive = BytesIO()
            service.write_batch_zip([request], archive)
            with ZipFile(archive) as zipped:
                assert zipped.namelist() == ["photo-01.png"] and zipped.read("photo-01.png") == raw
            with Image.open(BytesIO(raw)) as output, Image.open(BytesIO(preview)) as view:
                assert view.size == output.size == source.size
                for index, box in enumerate(boxes):
                    before = source.crop(box).convert("L")
                    after = output.crop(box).convert("L")
                    assert not any(a < 128 and b != 0 for a, b in zip(before.getdata(), after.getdata())), index
                for d in selected:
                    x, y, w, h = d["bbox"]
                    assert view.getpixel((x+w//2, y+h//2))[0] < 12
                for box in [(0, 815, 740, 1030), (760, 90, 1480, 570) if selected is rows else (760, 0, 1480, 1030)]:
                    assert source.crop(box).tobytes() == output.crop(box).tobytes()
        assert service.resolve_source(data["source_id"]).read_bytes() == buffer.getvalue()
        service.cleanup_analysis(data["analysis_id"])
