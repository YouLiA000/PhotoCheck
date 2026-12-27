"""Ticket, document, hotel and vehicle rules using the shared OCR coordinates."""

from __future__ import annotations

import re
from typing import Iterator, Sequence

from .ocr import TextBlock

_NO = r"(?:NO\.?|NUMBER|ID|#)"
# Prevent words embedded in IDs (e.g. the middle of an order number) acting
# as labels. Chinese and English labels share the same field boundaries.
LABELS = (
    r"(?P<passenger_name>(?:乘车人|乘机人|乘客|旅客|乘船人)(?:姓名)?|"
    r"(?<![A-Z0-9])(?:PASSENGER(?:\s*NAME)?|PAX(?:\s*NAME)?|NAME)(?![A-Z]))"
    rf"|(?P<ticket_number>(?<!发)(?:电子客票|电子票|客票|机票|车票|票)(?:号码|号)|"
    rf"(?<![A-Z0-9])(?:E[- ]?)?TICKET\s*{_NO})"
    rf"|(?P<travel_order>(?:购票|机票|车票|酒店|出行)?订单(?:编号|号)|(?<![A-Z0-9])ORDER\s*{_NO})"
    r"|(?P<booking_ref>订座(?:记录编号|编号|代码|号)|预订(?:编号|代码|号)|预定编号|"
    r"(?<![A-Z0-9])(?:PNR(?:\s*(?:CODE|NO\.?))?|BOOKING\s*(?:REF(?:ERENCE)?\.?|CODE|NO\.?|ID)|"
    r"RECORD\s*LOCATOR)(?![A-Z]))"
    rf"|(?P<passport>护照(?:号码|编号|号)|(?<![A-Z0-9])PASSPORT\s*{_NO})"
    rf"|(?P<driver_license>驾驶证(?:号码|编号|号)|驾照(?:号码|号)|驾驶证\s*证号|"
    rf"(?<![A-Z0-9])DRIVER(?:'S|S)?\s*LICEN[SC]E\s*{_NO})"
    rf"|(?P<student_id>学号|(?<![A-Z0-9])STUDENT\s*{_NO})"
    rf"|(?P<room_number>(?:入住|客房|酒店)?房间号|房号|入住房间|客房号|"
    rf"(?<![A-Z0-9])ROOM\s*{_NO})"
    r"|(?P<travel_stop>航班号?|车次|发车时间|座位号?|座号|席别|检票口|登机口|出发|到达|"
    r"起飞|到站|始发站|价格|票价|票种|楼层|入住时间|退房时间|入住日期|车牌号?|性别|"
    r"(?<![A-Z0-9])(?:FLIGHT|SEAT|BOARDING|GATE|FROM|TO|DATE|TIME|FARE|CLASS|DEPARTURE|ARRIVAL)(?![A-Z]))"
)
_TRIP = re.compile(
    r"火车票|汽车票|车次|车票|列车|高铁|客票|机票|购票|出行订单|登机牌|登机口|航班|乘机人|乘车人|乘客|旅客|"
    r"订座|酒店|客房|入住|(?<!发)票号|BOARDING\s*PASS|FLIGHT|PASSENGER|TICKET|HOTEL|BOOKING|PNR", re.I
)
_NAME = re.compile(
    r"(?:[\u3400-\u9fff]{2,5}(?![\u3400-\u9fff])|"
    r"[A-Za-z][A-Za-z'-]{1,23}(?:[ /]+[A-Za-z][A-Za-z'-]{0,23}){1,3}(?![A-Za-z]))"
)
_DOCUMENT = {
    "ticket_number": re.compile(r"(?:[0-9]{3} [0-9]{10}|[A-Za-z0-9][A-Za-z0-9-]{6,23})"),
    "travel_order": re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{6,29}"),
    "booking_ref": re.compile(r"[A-Za-z0-9]{6}"),
    "passport": re.compile(r"(?:[A-Za-z]{1,2}[0-9]{7,8}|[0-9]{8,9})"),
    "driver_license": re.compile(r"(?:[0-9]{17}[0-9Xx]|[0-9]{15}|[0-9]{12})"),
    "student_id": re.compile(r"[A-Za-z0-9]{6,18}"),
}
_DATE = re.compile(r"(?:19|20)\d\d[-/]?(?:0[1-9]|1[0-2])[-/]?(?:0[1-9]|[12]\d|3[01])$")
_ROOM = re.compile(r"(?:[A-Za-z]-?)?[0-9]{2,5}[A-Za-z]?(?![A-Za-z0-9:/.-]|\s*[层年月日点时分元人])")
_MORE_ROOMS = re.compile(r"\s*(?:、|,|和)\s*")
_PLATE = re.compile(
    r"[京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼]"
    r" *[A-HJ-NP-Z] *[·•.-]? *(?:[DF][A-HJ-NP-Z0-9][0-9]{4}|[0-9]{5}[DF]|[A-HJ-NP-Z0-9]{5})"
    r"(?![A-Z0-9])", re.ASCII | re.I
)


def plates(line: str) -> Iterator[tuple[int, int]]:
    for match in _PLATE.finditer(line):
        if sum(c.isdigit() for c in match[0]) >= 2:
            yield match.span()


def trip_rows(lines: list[str], blocks: Sequence[TextBlock]) -> set[int]:
    """Limit generic NAME / order labels to the same travel section or column."""
    anchors = [b.bbox for line, b in zip(lines, blocks) if _TRIP.search(line)]
    rows = set()
    for i, block in enumerate(blocks):
        x, y, w, h = block.bbox
        if any(abs(b-y) <= 8 * max(h, height) and x < a + width + h and a < x + w + h
               for a, b, width, height in anchors):
            rows.add(i)
    return rows


def labelled_values(kind: str, label: str, value: str, in_trip: bool) -> Iterator[tuple[int, int]]:
    """Yield half-open ranges within a label's cell. Never return the OCR text."""
    if kind == "passenger_name":
        if label.upper() == "NAME" and not in_trip:
            return
        name = _NAME.match(value)
        if name and not re.search(r"姓名|信息|须知|成人|儿童|请|填写|公司|UNKNOWN|NOT VALID", name[0], re.I):
            yield name.span()
        return
    if kind == "room_number":
        pos = 0
        while match := _ROOM.match(value, pos):
            yield match.span()
            separator = _MORE_ROOMS.match(value, match.end())
            if not separator:
                break
            pos = separator.end()
        return
    if kind == "travel_order" and not in_trip and not _TRIP.search(label):
        return
    match = _DOCUMENT[kind].match(value)
    if not match or re.match(r"[A-Za-z0-9/-]|\.[0-9]", value[match.end():]):
        return
    token = match[0]
    if token.endswith("-") or _DATE.fullmatch(token):
        return
    if kind == "booking_ref":
        if token.isdigit() or token.upper() in {"NUMBER", "RETURN", "PLEASE", "TICKET"}:
            return
    elif sum(c.isdigit() for c in token) < 4:
        return
    if kind == "passport" and len(token) not in (8, 9):
        return
    yield match.span()
