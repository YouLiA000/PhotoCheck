"""Match everyday fields on existing OCR lines. Raw values never leave this module."""

from __future__ import annotations

import re
from typing import Sequence

from ..contract import CARE_NUMBERS, CARE_RISK, FIELD_RISK, TRAVEL_RISK, Detection
from . import care, contacts, travel
from ._imgutil import iou
from .entities import _slice_box, find_entities
from .ocr import TextBlock
from .qr import QRHit

# Preserve indices into the original line, including full-width punctuation.
_WIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)}
_PASSWORD = re.compile(r"(?:登录|初始|临时|支付|查询|WiFi)?密码|口令", re.I)
_PASSWORD_PREFIX = re.compile(r"[\s】]*(?:为|是)?\s*[:=]?[\s【]*")
_PASSWORD_RUN = re.compile(r"[!-~]{4,}")
_LABEL = re.compile(
    care.LABELS + "|" + travel.LABELS
    + r"|(?P<contact_name>收件人|寄件人|发件人|收货人|联系人|姓名|收方姓名|寄方姓名)"
    r"|(?P<postal_address>(?:收货|寄件|收件|公司|工作|家庭|联系|详细|通讯)?地址|住址|门牌号)"
    r"|(?P<wechat>微信(?:号|ID)|微信(?=\s*:))"
    # OCR can join a phone number and an explicit QQ label. Bare QQ may be part of a booking code.
    r"|(?P<qq>(?<![A-Z])QQ号码?(?!群|[A-Z])|(?<![A-Z0-9])QQ(?!号|群|[A-Z]))"
    r"|(?P<otp>(?:短信|邮箱|登录|动态)?验证码|动态码)"
    rf"|(?P<password>{_PASSWORD.pattern})"
    r"|(?P<tracking>快递单号|物流单号|运单号|运单编号)"
    r"|(?P<bank_card>银行卡(?:号码|号)?|信用卡号|借记卡号|(?<![保社门])卡号)"
    r"|(?P<stop>取件码|倒计时|(?:联系|移动|固定)?(?:手机号?|电话)|联系方式|身份证号?|证件号|订单|"
    r"交易号|流水号|编号|金额|日期|时间|备注|邮编|车次|邮箱|[;|。\n])", re.I,
)
_SEPARATOR = re.compile(r"[\s:=】]*(?:为|是)?[\s:=【]*")
_RULES = {
    "contact_name": re.compile(r"[\u3400-\u9fff]{2,5}(?![\u3400-\u9fff])"),
    "postal_address": re.compile(r"[^;|。\n]{2,100}"),
    "wechat": re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{5,19}(?![a-zA-Z0-9_@.-])"),
    "qq": re.compile(r"[1-9][0-9]{4,11}(?![0-9a-zA-Z@人])"),
    "otp": re.compile(r"[0-9]{4,8}(?![0-9a-zA-Z:/.-]|\s*(?:秒|分|年|元))"),
    "tracking": re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{7,29}(?![A-Za-z0-9-])"),
}
_EMAIL = re.compile(
    r"(?<![a-zA-Z0-9_+./-])[a-zA-Z0-9_+-]+(?:\.[a-zA-Z0-9_+-]+)*"
    r"@(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,24}(?![a-zA-Z0-9_-])"
)
_CARD = re.compile(r"(?<![0-9A-Za-z])[1-9](?:[ -]?[0-9]){12,18}(?![ -]?[0-9]|[A-Za-z])")
_ADDRESS = re.compile(r"省|市|区|县|乡|镇|村|街|路|道|巷|弄|号|栋|幢|楼|层|单元|室|大厦|园区")
_PHONE = re.compile(r"1[3-9](?:[ -]?[0-9]){9}")


def _luhn(digits: str) -> bool:
    total = 0
    for index, digit in enumerate(reversed(digits)):
        n = int(digit) * (2 if index % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _neighbor(blocks: Sequence[TextBlock], i: int, *, below_only: bool = False) -> int | None:
    """The closest cell is a boundary even when its content fails to match."""
    x, y, w, h = blocks[i].bbox
    options = []
    for j, other in enumerate(blocks):
        a, b, _, height = other.bbox
        if i == j or not h / 2 <= height <= h * 2:
            continue
        if not below_only and abs(y - b) < h / 2 and -h / 3 <= a - x - w <= 4 * h:
            options.append((0, a, j))
        elif h * 0.65 < b - y <= 2.3 * h and abs(a - x) <= 1.6 * h:
            options.append((1, b + abs(a - x), j))
    return min(options)[2] if options else None


def _password_spans(blocks: Sequence[TextBlock], lines: list[str]):
    """Reserve a complete printable token before looking for any field boundaries.

    In particular, ';', '|', 'QQ' and apparent labels inside the token may all
    be literal password characters. Send only offsets and a review flag onward.
    """
    for i, line in enumerate(lines):
        for tag in _PASSWORD.finditer(line):
            j = i
            start = _PASSWORD_PREFIX.match(line, tag.end()).end()
            if start == len(line):
                j = _neighbor(blocks, i)
                if j is None:
                    continue
                start = _PASSWORD_PREFIX.match(lines[j]).end()
                if (_LABEL.match(lines[j], start) and re.match(r"[A-Za-z ]+[:=]", lines[j][start:])
                        and not lines[j][start:].upper().startswith("QQ")):
                    continue
            token = _PASSWORD_RUN.match(lines[j], start)
            if not token or set(token[0]) <= set("*.-_"):
                continue
            # A mask in an adjacent account must not discard a preceding password.
            # Keep the whole run for review: the separator may itself be part of the password.
            mask_at = token[0].find("**")
            # Require at least four password characters before the separator.
            if mask_at >= 0 and not re.search(r"[;|]|QQ[:=]", token[0][4:mask_at], re.I):
                continue
            ambiguous = (mask_at >= 0 or len(token[0]) > 64
                         or re.search(r"[;|].*[:=]|QQ[:=]|[;|]$", token[0], re.I)
                         or token.end() < len(lines[j]) and not lines[j][token.end()].isspace()
                         and not _LABEL.match(lines[j], token.end()))
            yield j, start, token.end(), bool(ambiguous or blocks[i].score < 0.8)


def _value_end(kind: str, value: str, label: str) -> int:
    match = _RULES[kind].match(value)
    if not match:
        return 0
    part = match[0]
    if kind == "contact_name" and re.search(r"公司|企业|大学|医院|公园|路口|广场|站点|请|填写|未知|保密|联系", part):
        return 0
    if kind == "tracking" and not re.search("[0-9]", part):
        return 0
    if kind == "postal_address":
        part = _PHONE.split(part)[0].rstrip(" ,，")
        if not _ADDRESS.search(part) and not (label == "门牌号" and re.fullmatch(r"[A-Za-z0-9-]{2,12}", part)):
            return 0
        if re.search(r"请填写|请输入|地址簿|https?://", part):
            return 0
    return len(part)


def _printed_code(block: TextBlock, line: str, hit: QRHit) -> tuple[int, int] | None:
    if not hit.decodable or not hit.payload or hit.symbology.upper() == "QRCODE":
        return None
    x, y, w, h = hit.bbox
    a, b, width, height = block.bbox
    if not (x <= a + width / 2 <= x + w and -height <= b - y - h <= 2 * height):
        return None
    compact = line.replace(" ", "").strip("*")
    if compact == hit.payload and re.fullmatch(r"[0-9A-Za-z.-]{3,48}", compact):
        return 0, len(line)
    return None


def _is_standalone_identifier(line: str) -> bool:
    """Only a full phone or ID match can replace a repeated number's entire box."""
    value = line.strip(" ")
    # EntityMatch.end is inclusive and refers to the original, possibly grouped text.
    return any(hit.start == 0 and hit.end == len(value) - 1 for hit in find_entities(value))


def detect_fields(blocks: Sequence[TextBlock], image_id: str, codes: Sequence[QRHit]):
    """Return safe records and occupied half-open spans for the legacy recognizer."""
    lines = [b.text.translate(_WIDTH) for b in blocks]
    plates = [list(travel.plates(line)) for line in lines]
    plate_spaces: set[tuple[int, int]] = set()
    spans: dict[int, list[tuple[int, int]]] = {}
    found: list[Detection] = []
    # Only per-image memory. No value, hash or group key enters a record.
    anchors: dict[str, set[str]] = {}

    def add(i: int, start: int, end: int, kind: str, basis: str, weak: bool = False) -> bool:
        occupied = spans.setdefault(i, [])
        if any(start < right and left < end for left, right in occupied):
            return False
        block = blocks[i]
        occupied.append((start, end))
        if basis == "label":
            key = lines[i][start:end].replace(" ", "")
            copy_kind = contacts.anchor(kind, key)
            if copy_kind:
                anchors.setdefault(key, set()).add(copy_kind)
        # OCR can normalize a full-width colon to half-width. Include the
        # separator in the box so the first narrow glyph is not left exposed.
        left = start - 1 if start and lines[i][start - 1] in ":= " else start
        # A plate's Latin letters/digits can be wider than half a CJK glyph.
        # Give it the intervening space on either side, never the next glyph.
        if kind == "postal_address" and left < start and lines[i][left] == " " and any(
            b == left for _, b in plates[i]
        ):
            plate_spaces.add((i, left))
            left = start
        right = end + 1 if kind == "license_plate" and (i, end) in plate_spaces else end
        found.append(Detection(
            id=f"det-{kind}-{len(found) + 1:03d}", image_id=image_id, kind="text",
            subtype=kind, bbox=_slice_box(block, left, right - 1, weighted=True),
            detector_score=round(float(block.score), 4), risk=FIELD_RISK[kind],
            details={"masked_preview": "****", "basis": basis,
                     "needs_review": bool(weak or block.score < 0.8)},
        ))
        return True

    def extend_address(j: int, *, weak: bool, labelled: bool) -> None:
        for _ in range(2):
            below = _neighbor(blocks, j, below_only=True)
            if below is None or labels[below]:
                return
            for offset, part in contacts.segments(lines[below], plates[below]):
                if not contacts.address_tail(part, labelled=labelled):
                    continue
                length = _value_end("postal_address", part, "")
                if length and add(below, offset, offset + length, "postal_address", "continuation", weak):
                    break
            else:
                return
            j = below

    for i, start, end, weak in _password_spans(blocks, lines):
        add(i, start, end, "password", "label", weak)

    labels = [[m for m in _LABEL.finditer(line)
               if not any(a <= m.start() < b for a, b in spans.get(i, ()))]
              for i, line in enumerate(lines)]
    trips = travel.trip_rows(lines, blocks)
    for i, line in enumerate(lines):
        for code in codes:
            pair = _printed_code(blocks[i], line, code)
            if pair:
                add(i, *pair, "barcode_text", "barcode")

    for i, tags in enumerate(labels):
        for index, tag in enumerate(tags):
            kind = tag.lastgroup
            if kind in {"stop", "travel_stop", "care_stop", "password"}:
                continue
            j = i
            stop = tags[index + 1].start() if index + 1 < len(tags) else len(lines[i])
            start = _SEPARATOR.match(lines[i], tag.end(), stop).end()
            if start == stop:
                if index + 1 < len(tags):
                    continue
                j = _neighbor(blocks, i)
                # In a table's header row the nearest right cell can itself
                # be a header. Only consider the aligned cell underneath it.
                if (kind in CARE_RISK and j is not None and labels[j]
                        and not lines[j][:labels[j][0].start()].strip()):
                    j = _neighbor(blocks, i, below_only=True)
                if j is None:
                    continue
                if blocks[j].bbox[1] - blocks[i].bbox[1] > blocks[i].bbox[3] / 2 and (
                    labels[j] or ":" in lines[j]
                ):
                    continue
                stop = labels[j][0].start() if labels[j] else len(lines[j])
                start = _SEPARATOR.match(lines[j], 0, stop).end()
            value = lines[j][start:stop]
            if kind in CARE_RISK:
                if (kind not in CARE_NUMBERS and j == i and start == tag.end()
                        and not tag[0].endswith("姓名") and not tag[0].isascii()):
                    continue
                length = care.value_end(kind, value)
                if not length:
                    continue
                weak = blocks[i].score < 0.8 or j != i or (kind in CARE_NUMBERS and " " in value[:length])
                add(j, start, start + length, kind, "label", weak)
                continue
            if kind in TRAVEL_RISK:
                for a, b in travel.labelled_values(kind, tag[0], value, i in trips):
                    add(j, start + a, start + b, kind, "label", blocks[i].score < 0.8)
                continue
            if kind == "bank_card":
                card = _CARD.match(value)
                if card:
                    valid = _luhn(re.sub("[ -]", "", card[0]))
                    add(j, start, start + card.end(), kind, "checksum" if valid else "label", not valid)
                continue
            length = _value_end(kind, value, tag[0])
            if not length or not add(j, start, start + length, kind, "label", blocks[i].score < 0.8):
                continue
            if kind == "postal_address" and stop == len(lines[j]):
                extend_address(j, weak=found[-1].details["needs_review"], labelled=True)

    for i, line in enumerate(lines):
        if anchors and not plates[i] and not labels[i] and not spans.get(i):
            # Only an isolated, unambiguous copy. A separately printed
            # barcode number already has its own, stronger evidence.
            matches = anchors.get(line.replace(" ", ""))
            # Keep standalone phones and IDs selected by default. An embedded
            # match would leave the prefix or suffix outside the redaction.
            if matches and len(matches) == 1 and not _is_standalone_identifier(line):
                kind = next(iter(matches))
                if not any(d.subtype == kind and iou(blocks[i].bbox, d.bbox) >= 0.75 for d in found):
                    add(i, 0, len(line), kind, "repeat" if kind in CARE_NUMBERS else "format", True)
        if not labels[i] and not spans.get(i):
            j = _neighbor(blocks, i) if len(line) <= 16 and not plates[i] else None
            neighbor = (lines[j], blocks[j]) if j is not None else None
            for offset, part in contacts.segments(line, plates[i]):
                for start, end, kind in contacts.candidate(part, blocks[i], neighbor):
                    if add(i, offset + start, offset + end, kind, "format", True) and kind == "postal_address":
                        extend_address(i, weak=True, labelled=False)
        for start, end in plates[i]:
            add(i, start, end, "license_plate", "format")
        for match in _EMAIL.finditer(line):
            add(i, *match.span(), "email", "format")
        for match in _CARD.finditer(line):
            if labels[i] or re.search(r"[*•￥¥]", line):
                continue
            digits = re.sub("[ -]", "", match[0])
            if _luhn(digits) and not find_entities(match[0]):
                add(i, *match.span(), "bank_card", "checksum", True)
    return found, spans
