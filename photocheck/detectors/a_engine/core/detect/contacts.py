"""Conservative context for unlabelled contact rows. Never infer a person's role."""

from __future__ import annotations

import re
from typing import Iterator, Sequence

from ..contract import CARE_NAMES, CARE_NUMBERS
from .entities import find_entities
from .ocr import TextBlock

_NAME = re.compile(r"[\u3400-\u9fff]{2,4}")
_NON_NAME = re.compile(
    r"电话|手机|联系|热线|客服|服务|咨询|投诉|举报|预约|收件|发件|寄件|运单|地址|"
    r"公司|部门|学校|医院|快递|号码|验证码|订单|拨打|发送|门店|时间|配送|取件|信息|签名|签收|备注"
)
_STREET = re.compile(r"[\u3400-\u9fff]{1,24}(?:路|街|道|巷|弄|村|里|小区|花园|公寓)")
_HOUSE = re.compile(r"[A-Za-z0-9一二三四五六七八九十-]{1,10}(?:号|栋|幢|单元|座|楼|室)")
_LOCATION = re.compile(r"[\u3400-\u9fff]{1,12}(?:省|市|区|县|镇|乡)")
_DETAIL = re.compile(r"(?:[A-Za-z0-9一二三四五六七八九十-]{1,10}(?:号楼?|栋|幢|单元|座|层|楼|室|弄)\s*){1,6}")
_NAMES = {*CARE_NAMES, "passenger_name", "contact_name"}
_NUMBERS = {*CARE_NUMBERS, "tracking", "ticket_number", "travel_order", "passport", "student_id",
            "driver_license", "booking_ref"}


def anchor(kind: str, text: str) -> str | None:
    """Which class can be suggested for an exact standalone copy on this image?"""
    if kind in _NAMES and _NAME.fullmatch(text) and not _NON_NAME.search(text):
        return "contact_name"
    if kind in _NUMBERS and (len(text) >= 8 or (kind == "booking_ref" and any(c.isdigit() for c in text))):
        return kind
    return None


def _address(line: str) -> bool:
    if not 5 <= len(line) <= 80 or re.search(r"[:@￥¥。;]|请|查询|附近|导航|前往|电话|费用", line):
        return False
    # A weak address must never consume an otherwise selected phone or ID.
    return bool(_STREET.search(line) and _HOUSE.search(line) and not find_entities(line))


def _phone_only(text: str) -> bool:
    return any(e.subtype == "phone" and e.start == 0 and e.end == len(text) - 1
               for e in find_entities(text))


def segments(line: str, plates: Sequence[tuple[int, int]]) -> Iterator[tuple[int, str]]:
    """Keep original offsets. Never join address clues across a plate."""
    if not plates:
        yield 0, line
        return
    start = 0
    for end, following in (*plates, (len(line), len(line))):
        part = line[start:end].strip(" ,，、\t")
        if part:
            yield line.index(part, start, end), part
        start = following


def candidate(line: str, block: TextBlock, neighbor: tuple[str, TextBlock] | None):
    """Return only ranges; short standalone names alone are not enough."""
    clean = line.strip()
    first = len(line) - len(line.lstrip())
    if not clean or len(clean) > 100:
        return
    phones = [e for e in find_entities(line) if e.subtype == "phone"]
    if len(phones) == 1:
        hit = phones[0]
        before = line[:hit.start].lstrip(" ,，|")
        prefix_start = hit.start - len(before)
        prefix = before.rstrip(" ,，|")
        if _NAME.fullmatch(prefix) and not _NON_NAME.search(prefix):
            yield prefix_start, prefix_start + len(prefix), "contact_name"
        elif _address(prefix):
            yield prefix_start, prefix_start + len(prefix), "postal_address"
        start = hit.end + 1
        rest = line[start:].lstrip(" ,，|")
        if _address(rest):
            yield len(line) - len(rest), len(line), "postal_address"
        return
    if phones:
        return
    if _address(clean) and _LOCATION.search(clean):
        yield first, first + len(clean), "postal_address"
        return
    if neighbor is None:
        return
    other = neighbor[0].strip()
    x, y, w, h = block.bbox
    a, b, _, _ = neighbor[1].bbox
    if (_NAME.fullmatch(clean) and not _NON_NAME.search(clean) and _phone_only(other)
            and abs(y - b) < h / 2 and 0 <= a - x - w <= 3 * h):
        yield first, first + len(clean), "contact_name"
    if b > y + h / 2 and _LOCATION.fullmatch(clean) and _address(other):
        yield first, first + len(clean), "postal_address"


def address_tail(text: str, *, labelled: bool) -> bool:
    if labelled and re.search(r"[0-9一二三四五六七八九十]+[号栋幢楼层室单]|路|街|巷", text):
        return True
    return bool(_DETAIL.fullmatch(text.strip()) or _address(text))
