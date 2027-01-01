"""Offline regression cases for repeated readings, mixed columns and uncertain contacts."""

from __future__ import annotations

from itertools import combinations

import numpy as np
import pytest

from app import service
from photocheck.detectors.a_engine.core.config import DEFAULT_CONFIG
from photocheck.detectors.a_engine.core.detect import entities, ocr
from photocheck.detectors.a_engine.core.detect.fields import detect_fields
from photocheck.detectors.a_engine.core.detect.ocr import TextBlock

PHONE = "138" + "0000" + "8826"
ID = "9" * 17 + "X"


def row(text, y=20, x=30):
    return TextBlock(text, (x, y, sum(12 if c.isascii() else 24 for c in text), 26), 0.98)


def match(rows):
    detected, spans = detect_fields(rows, "synthetic", [])
    legacy = entities.blocks_to_detections(rows, "synthetic", occupied=spans)
    return detected, legacy


def _cell_hits(parts):
    cells = []
    x = 30
    for part in parts:
        width = 12 * len(part)
        cells.append(TextBlock(part, (x, 20, width, 31), 0.99))
        x += width + 3
    merged = ocr._merge_same_line(cells, DEFAULT_CONFIG.ocr)
    return [d.bbox for d in match(merged)[1]]


def test_identifier_separators_at_cell_edges():
    other = PHONE[:-1] + "7"
    for sep in ("·", "-", "－", "_", "—", ".", " ", "　", "\t"):
        for cells in ([PHONE + sep, other], [PHONE, sep + other], [PHONE, sep, other]):
            last = 30 + sum(map(len, cells)) * 12 + 3 * (len(cells) - 1)
            assert _cell_hits(cells) == [(30, 20, 132, 31), (last - 132, 20, 132, 31)]


def test_identifier_splits_on_either_side():
    other = PHONE[:-1] + "7"
    for a, b in combinations(range(1, len(PHONE)), 2):
        pieces = [PHONE[:a], PHONE[a:b], PHONE[b:]]
        assert _cell_hits(pieces) == [(30, 20, 138, 31)]
        assert _cell_hits([other, *pieces]) == [(30, 20, 132, 31), (165, 20, 138, 31)]
        assert _cell_hits([*pieces, other]) == [(30, 20, 138, 31), (171, 20, 132, 31)]
        assert _cell_hits([*pieces, *pieces]) == [(30, 20, 138, 31), (171, 20, 138, 31)]


def test_recover_digit_gap_requires_clear_regular_strokes():
    block = TextBlock("顾宁" + PHONE, (5, 2, 150, 20), 0.99)
    image = np.full((26, 160, 3), 255, dtype=np.uint8)
    for x in [5, 21, *range(45, 146, 10)]:
        image[6:18, x:x + 6] = 0
    recovered = ocr._recover_digit_gap(block, image)
    assert recovered.parts == ((0, 2, (5, 2, 22, 20)), (2, 13, (45, 2, 110, 20)))
    assert ocr._recover_digit_gap(recovered, image) is recovered
    assert ocr._recover_digit_gap(block, np.maximum(image, 210)) is block
    image[6:18, 85:91] = 255
    assert ocr._recover_digit_gap(block, image) is block


@pytest.mark.parametrize("prefix,kind", [("顾宁", "contact_name"), ("青云路28号", "postal_address")])
def test_contact_and_trailing_phone_can_be_selected_independently(prefix, kind):
    for punct in ("，", ",", " ， "):
        line = TextBlock(punct + prefix + " " + PHONE, (60, 55, 480, 46), 0.99)
        fields, numbers = match([line])
        assert [d.subtype for d in fields + numbers] == [kind, "phone"]
        left, right = fields[0], numbers[0]
        assert left.bbox[0] + left.bbox[2] <= right.bbox[0]
        rows = [left.to_dict(), right.to_dict()]
        for chosen in ({left.id}, {right.id}, {left.id, right.id}):
            boxes = service._prepare_redaction_boxes(rows, 640, 160, selected_ids=chosen)
            service._check_retained_text(boxes, chosen, (640, 160))


@pytest.mark.parametrize("plate_first", [True, False])
@pytest.mark.parametrize("split", [True, False])
def test_unlabelled_address_and_plate_have_independent_defaults(plate_first, split):
    address, plate = "星河市青云路28号", "沪B12345"
    first, last = (plate, address) if plate_first else (address, plate)
    left = row(first)
    if split:
        right = row(last, x=left.bbox[0] + left.bbox[2] + 3)
        blocks = ocr._merge_same_line([left, right], DEFAULT_CONFIG.ocr)
    else:
        blocks = [row(first + " " + last)]
    assert len(blocks) == 1
    fields, legacy = match(blocks)
    assert not legacy
    assert sorted((d.subtype, d.details["needs_review"]) for d in fields) == [
        ("license_plate", False), ("postal_address", True)]
    a, b = sorted(fields, key=lambda d: d.bbox[0])
    assert a.bbox[0] + a.bbox[2] <= b.bbox[0]
    if split:
        assert (a.bbox, b.bbox) == (left.bbox, right.bbox)
    chosen = {d.id for d in fields if not d.details["needs_review"]}
    boxes = service._prepare_redaction_boxes([d.to_dict() for d in fields], 600, 100, selected_ids=chosen)
    service._check_retained_text(boxes, chosen, (600, 100))


def test_weak_address_never_bridges_a_plate_or_absorbs_it_on_the_next_line():
    plate = "沪B12345"
    fields, _ = match([row("星河市青云路 " + plate + " 28号")])
    assert [(d.subtype, d.details["needs_review"]) for d in fields] == [("license_plate", False)]
    fields, _ = match([row("星河市青云路28号"), row(plate + "，3栋201室", y=60)])
    assert sorted((d.subtype, d.details["needs_review"]) for d in fields) == [
        ("license_plate", False), ("postal_address", True), ("postal_address", True)]
    fields, numbers = match([row(PHONE + " 青云路28号 " + plate)])
    assert sorted(d.subtype for d in fields + numbers) == ["license_plate", "phone", "postal_address"]


def test_address_context_does_not_own_an_identifier_on_the_same_line():
    fields, legacy = match([row("星河市青云区朝阳路26号 " + ID)])
    assert not fields
    assert [d.subtype for d in legacy] == ["idcard"]


def test_labelled_address_can_break_between_street_and_number():
    fields, _ = match([row("地址:星河市青云区"), row("文一路", 63), row("28号", 104), row("电话:" + PHONE, 145)])
    assert [d.subtype for d in fields] == ["postal_address"] * 3
    assert [d.details["basis"] for d in fields] == ["label", "continuation", "continuation"]


def test_orientation_conflict_uses_second_reading_only_on_the_same_digits():
    wrong = TextBlock("X" + "6" * 17, (55, 754, 421, 33), 0.996)
    correct = TextBlock(ID, (53, 747, 426, 47), 0.983)
    result = ocr._dedupe([wrong, correct], 0.5)
    assert result == [correct]
    _, hits = match(result)
    assert [hit.subtype for hit in hits] == ["idcard"]
    for other in [TextBlock(ID, correct.bbox, 0.74), TextBlock(ID, (52, 747, 625, 47), 0.99),
                  TextBlock("X" + "8" * 17, correct.bbox, 0.99)]:
        assert ocr._dedupe([other, wrong], 0.5)[0] == wrong


def test_joined_cells_keep_real_widths_and_repeated_positions():
    blocks = [TextBlock("联系人:", (16, 20, 45, 20), 0.99),
              TextBlock("林小明", (62, 17, 140, 29), 0.97),
              TextBlock("电话:" + PHONE, (205, 18, 225, 24), 0.98),
              TextBlock("电话:" + PHONE, (432, 18, 213, 24), 0.98)]
    merged = ocr._merge_same_line(blocks, DEFAULT_CONFIG.ocr)
    assert len(merged) == 1
    fields, numbers = match(merged)
    assert [d.subtype for d in fields] == ["contact_name"]
    assert sum(fields[0].bbox[::2]) == 202
    assert [d.subtype for d in numbers] == ["phone", "phone"]
    assert [sum(d.bbox[::2]) for d in numbers] == [430, 645]
    assert numbers[1].bbox[0] > 432


@pytest.mark.parametrize("value", ["BX" + PHONE + "LM", ID + "ZU", "PK" + ID, "PK" + ID + "AE"])
def test_only_full_standalone_identifiers_override_repeat(value):
    labelled, separate = row("保单号:" + value), row(value, 128)
    fields, legacy = match([labelled, separate])
    assert not legacy
    assert [d.subtype for d in fields] == ["policy_number", "policy_number"]
    assert fields[1].bbox == separate.bbox
    assert fields[1].details == {"basis": "repeat", "needs_review": True, "masked_preview": "****"}


@pytest.mark.parametrize("token, kind", [(PHONE, "phone"), (ID, "idcard")])
def test_whole_standalone_number_stays_selected(token, kind):
    fields, legacy = match([row("保单号:" + token), row("  " + token + "  ", 120)])
    assert len(fields) == 1 and [d.subtype for d in legacy] == [kind]
    assert not service._public_detection(legacy[0].to_dict())["needs_review"]


@pytest.mark.parametrize("rows, expected", [
    ([row("林小明 " + PHONE)], ["contact_name"]),
    ([row("陈小雨"), row(PHONE, x=138)], ["contact_name"]),
    ([row("顾宁 " + PHONE + " 青云路28号")], ["contact_name", "postal_address"]),
    ([row("星河市青云区朝阳路26号"), row("2栋501室", 63)], ["postal_address"] * 2),
    ([row("星河市青云区"), row("朝阳路26号", 63), row("2栋501室", 104)], ["postal_address"] * 3),
    ([row("星河市青云区朝阳路26号"), row("2栋501室", 63, x=630)], ["postal_address"]),
])
def test_context_candidates_are_weak_and_separate(rows, expected):
    fields, original = match(rows)
    assert [d.subtype for d in fields] == expected
    assert all(d.details["needs_review"] and d.details["masked_preview"] == "****" for d in fields)
    assert len(original) == int(any(PHONE in r.text for r in rows))


@pytest.mark.parametrize("line", ["林小明", "电话 " + PHONE, "客服 " + PHONE, "咨询热线" + PHONE,
                                  "联系电话：" + PHONE, "请前往星河市朝阳路28号", "东方广场", "楼层 22",
                                  "会议室401", "费用：200元", "星河路公交站", "取件码 1234"])
def test_no_name_or_address_from_generic_text(line):
    assert not match([row(line)])[0]


@pytest.mark.parametrize("label, value, kind", [
    ("收件人", "蒋晓晴", "contact_name"), ("患者姓名", "周晓", "contact_name"),
    ("乘客姓名", "任晓", "contact_name"), ("运单号", "YT89345789", "tracking"),
    ("电子客票号", "TK79348765", "ticket_number"), ("订座编号", "X3QQ5A", "booking_ref"),
    ("护照号", "EA2345678", "passport"), ("学号", "X20267489", "student_id"),
])
def test_repeated_values_are_exact_local_and_role_neutral(label, value, kind):
    bare = row(value, 130)
    fields, _ = match([bare, row(label + ":" + value), row(value + "Z", 200)])
    copies = [d for d in fields if d.bbox[1] >= 130]
    assert len(copies) == 1
    assert copies[0].bbox == bare.bbox and copies[0].subtype == kind
    assert copies[0].details["needs_review"]
    assert not match([bare])[0]


def test_conflicting_number_labels_do_not_guess_or_expose_a_repeat():
    value = "XY923478"
    fields, _ = match([row("保单号:" + value), row("运单号:" + value, 96), row(value, 155)])
    assert [f.subtype for f in fields] == ["policy_number", "tracking"]
