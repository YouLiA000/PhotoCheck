"""K-04 sensitive entity detection (owner: A). Two base types: phone, ID card.

Narrowed to these two on purpose: the time saved goes into threshold tuning and
negative-sample testing, which is where the accuracy actually comes from.

The important v1.3 change is the three-state ID-card checksum. A number that
fails the checksum still has to be reported, because a one-digit typo leaks the
same person; it is only downgraded to risk 2 with
`idcard_check = fail` so the UI can say "looks like an ID, checksum failed".

Three implementation rules:
1. Matching runs on NORMALISED text (full-width to half-width, separators
   removed) but bboxes must map back to the ORIGINAL character positions;
2. plaintext goes only into the SecretStore; serialisable records carry
   `masked_preview` and nothing else;
3. the ID-card context keyword requirement is a switch, not hard-coded, because
   K-04's fallback needs to tighten it when false positives are high.

Two rule fixes from the 2026-11-06 measurement round:
- An 18-digit string can satisfy MOD 11-2 and still not be an ID card, because a
  serial number can be constructed to pass. The birth-date segment has to name a
  real date; when it does not, the match is dropped (`idcard_birth_date_valid`).
- Phones may carry `+86` / `0086`; the old pattern missed them because of the
  digit lookbehind (BC-0005). The country code is inside the reported span, so a
  redaction box covers it too.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Sequence

try:
    from photocheck.contract.masking import mask_idcard, mask_phone
except ModuleNotFoundError:
    # Upstream A tests import this module as top-level ``core.*``. Add the
    # integrated repository root so both entry styles use one implementation.
    _REPO_ROOT = Path(__file__).resolve().parents[5]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    from photocheck.contract.masking import mask_idcard, mask_phone

from ..config import DEFAULT_CONFIG, OcrConfig
from ..contract import BBox, Detection
from ..secret_store import SecretStore
from ._imgutil import union
from .ocr import TextBlock

__all__ = [
    "EntityMatch",
    "PHONE_RE",
    "IDCARD_RE",
    "IDCARD_CONTEXT_KEYWORDS",
    "normalize_with_index",
    "idcard_check",
    "idcard_birth_date_valid",
    "mask_phone",
    "mask_idcard",
    "find_entities",
    "scan_text",
    "blocks_to_detections",
]

# Phone: 1[3-9] followed by 9 digits, no digit on either side, optionally
# carrying the country code. BC-0005: `+86 138 0013 8000` was missed entirely
# because the lookbehind saw the `6`.
PHONE_RE = re.compile(r"(?<!\d)(?:(?:\+86|0086)1[3-9]\d{9}|1[3-9]\d{9})(?!\d)")
# ID card: 18 chars, last may be X. The checksum is evaluated separately, never
# as part of the match, so a typo is still reported instead of silently dropped.
IDCARD_RE = re.compile(r"(?<!\d)\d{17}[\dX](?!\d)")

IDCARD_CONTEXT_KEYWORDS = ("身份证", "公民身份号码", "身份号码", "证件号", "有效期限")

# Separators dropped during normalisation (spec allows spaces and hyphens)
_SEPARATORS = {" ", "\t", "\u3000", "-", "_", "－", "—", "·", "."}

ISO7064_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
ISO7064_CODES = "10X98765432"

RISK_BY_IDCARD_CHECK = {"pass": 3, "fail": 2, "na": 2}
PHONE_RISK = 2


@dataclass(frozen=True)
class EntityMatch:
    subtype: str
    value: str  # normalised plaintext; SecretStore only
    start: int  # char index in the original text (inclusive)
    end: int  # char index in the original text (inclusive)
    check: str = "na"  # idcard: pass / fail / na；phone: na


def normalize_with_index(text: str) -> tuple[str, list[int]]:
    """Full-width to half-width, drop separators, and keep the mapping
    normalised[i] -> original[idx[i]] so bboxes can be mapped back."""
    out: list[str] = []
    index: list[int] = []
    for i, ch in enumerate(text):
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:  # full-width ASCII
            ch = chr(code - 0xFEE0)
        elif code == 0x3000:  # ideographic space
            ch = " "
        if ch in _SEPARATORS:
            continue
        out.append(ch.upper())
        index.append(i)
    return "".join(out), index


def idcard_check(number: str) -> str:
    """ISO 7064:1983 MOD 11-2 checksum. Returns pass / fail / na."""
    n = (number or "").strip().upper()
    if len(n) != 18 or not re.fullmatch(r"\d{17}[\dX]", n):
        return "na"
    total = sum(int(c) * w for c, w in zip(n[:17], ISO7064_WEIGHTS))
    return "pass" if ISO7064_CODES[total % 11] == n[17] else "fail"


def idcard_birth_date_valid(number: str) -> bool:
    """Positions 7-14 must be a real calendar date.

    A serial number can be built to satisfy the MOD 11-2 checksum (C's dev set
    has one: 2026-13-32), so the checksum alone does not prove an ID card.
    `strptime` rejects month 13, day 32 and 30 February for us.

    Deliberately NOT checked: whether the date is in the future. A genuine ID
    only ever carries a past date, but an OCR misread of one date digit can push
    it forward, and dropping a real ID number leaks it. Calendar validity is the
    part that cannot be reached by a plausible typo.
    """
    try:
        birthday = datetime.strptime(number[6:14], "%Y%m%d")
    except (TypeError, ValueError):
        return False
    return 1800 <= birthday.year <= 2100


def find_entities(text: str) -> list[EntityMatch]:
    """Find every sensitive entity in one text block.

    ID cards are matched first and their spans are reserved, so an 18-digit
    number cannot be partly consumed by the phone rule.
    """
    if not text:
        return []
    norm, index = normalize_with_index(text)
    if not norm:
        return []

    taken: list[tuple[int, int]] = []
    found: list[EntityMatch] = []

    for m in IDCARD_RE.finditer(norm):
        s, e = m.span()
        check = idcard_check(m.group(0))
        # Reserve the span either way: an 18-digit run must never be carved up
        # by the phone rule, whether or not we end up reporting it.
        taken.append((s, e))
        if check == "pass" and not idcard_birth_date_valid(m.group(0)):
            # Checksum-valid but impossible birth date -> a serial number, not a
            # citizen ID. Only the checksum-pass case is dropped: a failing
            # checksum with an odd date is still a typo'd real number and leaks
            # the same person, so it stays reported as `fail` / risk 2.
            continue
        found.append(
            EntityMatch(
                subtype="idcard",
                value=m.group(0),
                start=index[s],
                end=index[e - 1],
                check=check,
            )
        )

    for m in PHONE_RE.finditer(norm):
        s, e = m.span()
        if any(s < te and ts < e for ts, te in taken):
            continue
        found.append(
            EntityMatch(subtype="phone", value=m.group(0), start=index[s], end=index[e - 1], check="na")
        )

    found.sort(key=lambda x: x.start)
    return found


def _slice_box(block: TextBlock, start: int, end: int, *, weighted: bool = False) -> BBox:
    """Convert a character span inside a block into a pixel box.

    Prefer real fragment edges over a uniform character-width estimate,
    especially for labels and values recognised at different font sizes.
    """
    if block.parts:
        bounds = None
        for a, b, box in block.parts:
            if a <= end and start < b:
                part = TextBlock(block.text[a:b], box, block.score)
                crop = _slice_box(part, max(0, start - a), min(b - 1, end) - a, weighted=weighted)
                bounds = crop if bounds is None else union(bounds, crop)
        if bounds is not None:
            return bounds
    x, y, w, h = block.bbox
    n = max(1, len(block.text))
    start = max(0, min(start, n - 1))
    end = max(start, min(end, n - 1))
    right = end + 1
    if weighted:
        # A Chinese label next to ASCII digits occupies about twice as much space.
        units = [0]
        for char in block.text:
            units.append(units[-1] + (1 if char.isascii() else 2))
        start, right, n = units[start], units[right], units[-1]
    x0 = x + int(round(start / n * w))
    x1 = x + int(round(right / n * w))
    x0 = max(x, min(x0, x + w - 1))
    x1 = max(x0 + 1, min(x1, x + w))
    return (x0, y, x1 - x0, h)


def _near_context(block: TextBlock, blocks: Sequence[TextBlock], keywords: Sequence[str]) -> bool:
    if any(k in block.text for k in keywords):
        return True
    by, bh = block.bbox[1], block.bbox[3]
    reach = 2.5 * bh  # about one line above and below
    for other in blocks:
        if other is block:
            continue
        oy, oh = other.bbox[1], other.bbox[3]
        gap = max(0, max(by, oy) - min(by + bh, oy + oh))
        if gap > reach:
            continue
        if any(k in other.text for k in keywords):
            return True
    return False


def blocks_to_detections(
    blocks: Sequence[TextBlock],
    image_id: str,
    *,
    cfg: OcrConfig | None = None,
    store: SecretStore | None = None,
    require_idcard_context: bool | None = None,
    occupied: dict[int, list[tuple[int, int]]] | None = None,
) -> list[Detection]:
    """K-03 text blocks -> K-04 Detections (kind=text).

    Plaintext is written to `store` (when given) under `<detection_id>:raw`.
    The record itself only ever holds `masked_preview`.
    """
    cfg = cfg or DEFAULT_CONFIG.ocr
    require_ctx = cfg.require_idcard_context if require_idcard_context is None else require_idcard_context

    counters = {"phone": 0, "idcard": 0}
    detections: list[Detection] = []

    for index, block in enumerate(blocks):
        # OCR can emit the same line twice inside one block. Real case
        # (real-001.jpg): '地址：上海市...收件人：张三139-1234-5678收件人：张三139-1234-5678'
        # - one block, the person line repeated. Both occurrences match the phone
        # rule, so the record carried two boxes for one printed number, each
        # counting as a separate detection. The count is wrong and the user sees
        # two overlapping boxes over one number.
        #
        # Deduplicating per block on (subtype, value) is the cheap, safe guard:
        # the same value in the SAME block is an OCR artefact, while the same
        # value in two different blocks is two real places on the page (both
        # must stay, that is not a duplicate).
        # Separate OCR cells are physical copies even if same-line merging
        # placed them in one block. Keep the original single-cell guard.
        seen_in_block: set[tuple[str, str, int]] = set()
        for ent in find_entities(block.text):
            if occupied and any(ent.start >= s and ent.end < e for s, e in occupied.get(index, ())):
                continue
            cell = next((a for a, b, _ in block.parts if a <= ent.start < b), 0)
            key = (ent.subtype, ent.value, cell)
            if key in seen_in_block:
                continue
            seen_in_block.add(key)

            if ent.subtype == "idcard" and require_ctx and not _near_context(block, blocks, IDCARD_CONTEXT_KEYWORDS):
                continue

            counters[ent.subtype] += 1
            det_id = f"det-{ent.subtype}-{counters[ent.subtype]:03d}"

            if ent.subtype == "phone":
                details: dict[str, object] = {"masked_preview": mask_phone(ent.value)}
                risk = PHONE_RISK
            else:
                details = {"masked_preview": mask_idcard(ent.value), "idcard_check": ent.check}
                risk = RISK_BY_IDCARD_CHECK.get(ent.check, 2)

            # Share the field locator's width model when another field occupies
            # this block, including when a phone is the final item on the line.
            # Trailing separators alone (e.g. a middle dot) are not another field.
            suffix, _ = normalize_with_index(block.text[ent.end + 1:])
            weighted = bool(suffix or (occupied and occupied.get(index)))
            detections.append(
                Detection(
                    id=det_id,
                    image_id=image_id,
                    kind="text",
                    subtype=ent.subtype,
                    bbox=_slice_box(block, ent.start, ent.end, weighted=weighted),
                    detector_score=round(float(block.score), 4),
                    risk=risk,
                    details=details,
                )
            )
            if store is not None:
                store.put(f"{det_id}:raw", ent.value)

    detections.sort(key=lambda d: (d.bbox[1], d.bbox[0]) if d.bbox else (0, 0))
    return detections


def scan_text(text: str, image_id: str = "text-scan") -> list[Detection]:
    """Convenience: run entity detection on a string, bypassing OCR.

    Used by unit tests and by command-line debugging, never in the pipeline.
    """
    block = TextBlock(text=text, bbox=(0, 0, max(1, len(text) * 10), 20), score=1.0)
    return blocks_to_detections([block], image_id)
