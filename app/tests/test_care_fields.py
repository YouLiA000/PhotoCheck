"""Synthetic OCR lines only. Never persist a person's name or an identifier."""

import pytest
from PIL import Image

from app import delivery, service
from contract.risk_explain import label_of
from contract.risk_rules import detection_risk
from contract.validate_records import _SchemaChecker, load_schema
from contract.validate_records import validate_records as shared_validate
from photocheck.contract import build_redaction_plan, validate_record, validate_records
from photocheck.contract.field_policy import SOLID_FIELDS
from photocheck.contract.masking import mask_for
from photocheck.detectors.a_engine.core.contract import CARE_NUMBERS, CARE_RISK, Detection
from photocheck.detectors.a_engine.core.detect import ocr
from photocheck.detectors.a_engine.core.detect.fields import detect_fields
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock
from photocheck.detectors.a_engine.core.detect.pipeline import analyze

CASES = {
    "patient_name": (["患者姓名:林小明", "就诊人：杨晓", "体检人姓名:苏 云", "Patient Name: Li Ming"],
                     ["患者须知", "患者：内科", "患者姓名：请填写", "患者签名：顾晓"]),
    "policyholder_name": (["投保人姓名：许晴", "投保人:林小明", "投保人 姓名顾川", "Policyholder Name: Li Wei"],
                          ["投保人：本人", "投保人信息", "投保人：公司", "投保人签字：赵明"]),
    "insured_name": (["被保险人姓名：任晴", "被保人:周一", "被保险人：苏晓", "Insured Name: An Lee"],
                     ["被保险人姓名：同上", "被保险人年龄：28", "被保险人：待定", "Insured Name: Not Known"]),
    "medical_record": (["病历号：BL123456", "病案编号:HA-9357", "MRN:Z27316", "Medical Record No. 921657"],
                       ["病历号：2026-12-28", "病历编号：125.30元", "病历号：1254mg", "科室：内科"]),
    "visit_number": (["门诊号：MZ53417", "就诊卡号：Y234890", "住院号:021637", "体检编号:TJ34561"],
                     ["挂号费:1254元", "就诊号：1234.56", "床号:1382", "就诊号：2099年12月"]),
    "social_security": (["社保号：S745600", "社会保障号码：A1254237", "社保卡卡号:E178902",
                         "Social Security No: 88345109"],
                        ["社保缴费:9000", "社会保障卡有效期：20270101", "社保号：****7839", "社保号：2026/03/21"]),
    "health_insurance": (["医保卡号：Y677800", "医疗保险个人编号：H024682", "医保号：８７５４３", "医保编号:YB879421"],
                         ["医保支付:4330", "医保号：1000 ml", "检验项目:1045", "医保号：****"]),
    "policy_number": (["保单号：P890913", "保险单号码：XN-92178", "保险合同编号:BZ983521", "Policy No. H234923"],
                      ["保险期间：20250101", "保单号：20260205", "保单号：6000元", "保费：2300.50"]),
}


def block(text, x=20, y=20, score=0.98):
    return TextBlock(text, (x, y, sum(10 if c.isascii() else 20 for c in text), 25), score)


def reject(record):
    assert _SchemaChecker(load_schema()).validate(record)
    assert not shared_validate(record).ok
    with pytest.raises(ValueError):
        validate_record(record)
    with pytest.raises(ValueError):
        Detection.from_dict(record)


@pytest.mark.parametrize("kind", CASES)
def test_care_fields(kind):
    assert set(CASES) == set(CARE_RISK) == set(load_schema()["$defs"]["careSubtype"]["enum"])
    positive, negative = CASES[kind]
    for i, line in enumerate(positive):
        row = block(line)
        found, _ = detect_fields([row], "demo", [])
        assert [d.subtype for d in found] == [kind], i
        item = found[0]
        assert item.risk == detection_risk("text", kind)
        assert item.details == {"basis": "label", "masked_preview": "****", "needs_review": False}
        assert mask_for("text", kind, line) == "****"
        assert sum(item.bbox[::2]) == sum(row.bbox[::2])
        record = item.to_dict()
        assert record["contract_version"] == "photocheck/v4.3"
        assert label_of(record) == service.FIELD_NAMES[kind]
        assert shared_validate(record).ok and not _SchemaChecker(load_schema()).validate(record)
        validate_record(record)
        assert Detection.from_dict(record) == item
    for version in ("photocheck/v4", "photocheck/v4.1", "photocheck/v4.2"):
        reject(dict(record, contract_version=version))
    for details in ({"masked_preview": "bad"}, {"payload": "bad"}, {"basis": "repeat"},
                    {"basis": "format"}, {"raw_text": "bad"}):
        reject(dict(record, details={**record["details"], **details}))
    if kind not in CARE_NUMBERS:
        reject(dict(record, details={**record["details"], "basis": "repeat", "needs_review": True}))
    for i, line in enumerate(negative):
        assert not detect_fields([block(line)], "demo", [])[0], i


def test_grouped_number_is_complete_and_amount_is_not_a_prefix():
    rows = [block("医保号：YB1234 9376费用:2378.50"), block("保单号：1234,560.00元", y=80)]
    found, spans = detect_fields(rows, "demo", [])
    assert len(found) == 1 and found[0].details["needs_review"]
    assert spans == {0: [(4, 15)]}


def test_mixed_roles_and_table_layout():
    rows = [block("患者姓名:顾宁年龄:19投保人:肖晓被保险人:顾宁保费:9500"),
            block("病历号", y=100), block("医保号", x=120, y=100),
            block("M12365", y=140), block("H98365", x=120, y=140),
            block("保单号", y=200), block("AB928761", x=112, y=200),
            block("住院号:ZY20985", y=260, score=0.65)]
    items, _ = detect_fields(rows, "demo", [])
    assert [d.subtype for d in items] == ["patient_name", "policyholder_name", "insured_name",
                                         "medical_record", "health_insurance", "policy_number", "visit_number"]
    assert [d.bbox for d in items[3:6]] == [rows[i].bbox for i in (3, 4, 6)]
    assert len({d.id for d in items}) == len({d.bbox for d in items}) == 7
    assert [d.details["needs_review"] for d in items] == [False] * 3 + [True] * 4


def test_repeats_are_weak_local_and_unambiguous():
    token = "BX12345678"
    loose = block(token, y=200)
    rows = [loose, block("保单号:" + token), block("保险单号:" + token, y=70),
            block("费用:" + token, y=120), block("BX12345679", y=160)]
    found, _ = detect_fields(rows, "demo", [])
    assert [d.details["basis"] for d in found] == ["label", "label", "repeat"]
    assert found[-1].bbox == loose.bbox and found[-1].details["needs_review"]
    record = found[-1].to_dict()
    validate_record(record)
    assert shared_validate(record).ok and Detection.from_dict(record) == found[-1]
    reject(dict(record, details={**record["details"], "needs_review": False}))
    assert len(detect_fields([*rows, block("病案号:" + token, y=270)], "demo", [])[0]) == 3
    assert not detect_fields([loose], "another", [])[0]


def test_social_security_and_identity_overlap(monkeypatch):
    number = "9" * 17 + "X"
    rows = [block("社保号:" + number), block(number, x=90), block("身份证号:" + number, y=100),
            block(number, y=155)]
    monkeypatch.setattr(ocr, "detect_text_blocks", lambda *args, **kwargs: rows)
    result = analyze(Image.new("RGB", (800, 200)), "demo", kinds=("text",))
    assert not result.warnings
    assert sorted(d["subtype"] for d in result.detections) == ["idcard", "idcard", "social_security"]
    assert all(not d["details"].get("needs_review") for d in result.detections)


def test_care_plan_and_unplanned_gate():
    rows = [block(cases[0][0], y=20 + 60*i) for i, cases in enumerate(CASES.values())]
    items = [d.to_dict() for d in detect_fields(rows, "demo", [])[0]]
    image = {"contract_version": "photocheck/v4", "record_type": "ImageDescriptor", "image_id": "demo",
             "width": 960, "height": 600, "orientation": "exif_transposed", "coordinate_space": "top_left_pixels"}
    decisions = [{"record_type": "Decision", "contract_version": "photocheck/v4",
                  "finding_id": d["id"], "revision": 1, "action": "redact"} for d in items]
    plan = build_redaction_plan(image, items, decisions, revision=1,
                                method_by_finding={d["id"]: "blur" for d in items})
    records = [image, *items, *decisions, plan]
    validate_records(records)
    assert shared_validate(records).ok
    assert SOLID_FIELDS.intersection(CARE_RISK) == set(CARE_NUMBERS)
    for d, region in zip(items, plan["items"]):
        if d["subtype"] not in CARE_NUMBERS:
            assert region["method"] == "blur"
            continue
        assert region["method"] == "solid"
        region["method"] = "mosaic"
        assert not shared_validate(records).ok
        with pytest.raises(ValueError, match="solid"):
            validate_records(records)
        region["method"] = "solid"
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
    assert "敏感字段" in outcome["delivery"]["reasons"][0]
