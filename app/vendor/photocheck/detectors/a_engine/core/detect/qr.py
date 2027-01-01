"""K-05 QR detection and decoding (owner: A).

Rules from spec K-05:
1. An undecodable code is still reported as a box with `decodable = false`.
   The user must see "there is a code here and I cannot read it", not nothing.
2. 1D barcodes are reported too, with subtype `qr_code`.
3. Fully offline: `urllib.parse` only parses hostnames, it never issues a request.

Two stages: `detect_qr()` returns raw QRHit objects (payload is plaintext and must
never be serialised); `build_detections()` converts them into v4 records, sending
the payload to the SecretStore and keeping only `decodable` plus a typed summary.

Fallback: OpenCV can decode QR codes and locate some damaged linear barcodes.
Only pyzbar supplies decoded linear payloads.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from ..config import DEFAULT_CONFIG, QrConfig
from ..contract import BBox, ContractError, Detection
from ..secret_store import SecretStore
from ._imgutil import crop, iou, to_bgr
from .linear import rectified, regular_modules
from .qr_classify import classify
from .qr_evidence import count_finder_patterns, has_qr_evidence

__all__ = [
    "QRHit",
    "pyzbar_available",
    "cv2_available",
    "available",
    "detect_qr",
    "build_detections",
]

_ONE_D_BARCODES = {
    "EAN13",
    "EAN8",
    "UPCA",
    "UPCE",
    "CODE128",
    "CODE39",
    "CODE93",
    "ITF",
    "I25",
    "CODABAR",
    "DATABAR",
    "DATABAR_EXP",
}


@dataclass(frozen=True)
class QRHit:
    """Raw decode result. `payload` is plaintext: SecretStore only."""

    payload: str | None
    bbox: BBox
    decodable: bool
    symbology: str  # QRCODE / EAN13 / qr_fallback


def pyzbar_available() -> bool:
    try:
        import pyzbar.pyzbar  # noqa: F401
        from PIL import Image  # noqa: F401
    except Exception:
        return False
    return True


def backend() -> str:
    """Which decoder is actually in use.

    pyzbar reads QR codes and 1D barcodes; the cv2 fallback reads QR codes only.
    That is a hard capability gap and it must not be silent: when the libzbar DLL
    failed to load on one host, everything ran on the cv2 fallback for a whole
    sprint while the status line kept reporting `ok`.
    """
    if pyzbar_available():
        return "pyzbar"
    if cv2_available():
        return "cv2"
    return "none"


def cv2_available() -> bool:
    try:
        import cv2  # noqa: F401
    except Exception:
        return False
    return True


def available() -> bool:
    return pyzbar_available() or cv2_available()


def _clamp_box(x0: float, y0: float, x1: float, y1: float, bounds: tuple[int, int]) -> BBox:
    bw, bh = bounds
    xi0 = max(0, min(int(round(x0)), bw - 1))
    yi0 = max(0, min(int(round(y0)), bh - 1))
    xi1 = max(xi0 + 1, min(int(round(x1)), bw))
    yi1 = max(yi0 + 1, min(int(round(y1)), bh))
    return (xi0, yi0, xi1 - xi0, yi1 - yi0)


def _variants(arr: Any, cfg: QrConfig) -> list[tuple[Any, float]]:
    """Three variants, tried in order: grayscale, 2x upscale, adaptive threshold."""
    import cv2

    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr
    out: list[tuple[Any, float]] = [(gray, 1.0)]

    h, w = gray.shape[:2]
    longest = max(h, w)
    scale = 1.0
    if longest * cfg.upscale <= cfg.upscale_max_long_side:
        scale = cfg.upscale
        out.append(
            (
                cv2.resize(gray, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC),
                scale,
            )
        )

    block = cfg.adaptive_block if cfg.adaptive_block % 2 == 1 else cfg.adaptive_block + 1
    block = max(3, min(block, (min(gray.shape[:2]) // 2) * 2 - 1))
    if block >= 3:
        binary = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, block, 10
        )
        out.append((binary, 1.0))
    return out


def _decode_pyzbar(proc: Any, scale: float, offset: tuple[int, int], bounds: tuple[int, int]) -> list[QRHit]:
    from PIL import Image
    from pyzbar import pyzbar

    # No `symbols` filter: 1D barcodes must be reported too (spec K-05, rule 2)
    try:
        decoded = pyzbar.decode(Image.fromarray(proc))
    except Exception:
        return []

    hits: list[QRHit] = []
    for item in decoded:
        poly = getattr(item, "polygon", None) or []
        if poly:
            xs = [p.x / scale + offset[0] for p in poly]
            ys = [p.y / scale + offset[1] for p in poly]
        else:
            rect = getattr(item, "rect", None)
            if rect is None:
                continue
            xs = [rect.left / scale + offset[0], (rect.left + rect.width) / scale + offset[0]]
            ys = [rect.top / scale + offset[1], (rect.top + rect.height) / scale + offset[1]]
        payload = item.data.decode("utf-8", errors="replace") if item.data else ""
        hits.append(
            QRHit(
                payload=payload or None,
                bbox=_clamp_box(min(xs), min(ys), max(xs), max(ys), bounds),
                decodable=bool(payload),
                symbology=str(getattr(item, "type", "QRCODE")).upper(),
            )
        )
    return hits


def _local_bbox(quad: Any, shape: tuple[int, ...]) -> BBox:
    """Quad -> box in the coordinate space of `gray` (before the ROI offset)."""
    xs, ys = quad[:, 0], quad[:, 1]
    return _clamp_box(xs.min(), ys.min(), xs.max(), ys.max(), (shape[1], shape[0]))


def _accept_undecoded(gray: Any, local_bbox: BBox, cfg: QrConfig, payload: str) -> bool:
    """A payload is proof of a code; without one the box must show finder patterns.

    This is where the false positives came from: when a decode fails cv2 still
    returns a quad, and on dense text that quad covers an address block. Keeping
    every such box as `qr_unknown` gave 7 false positives on C's dev set.
    """
    if payload:
        return True
    if min(local_bbox[2], local_bbox[3]) < cfg.finder_min_side_px:
        return False
    return has_qr_evidence(
        gray, local_bbox, min_finders=cfg.finder_min_count, tol=cfg.finder_ratio_tol
    )


def _multi_quads(detector: Any, gray: Any) -> list[tuple[Any, str]]:
    """Multi-QR detection that survives OpenCV's changing return shapes.

    OpenCV 4.10: `detectMulti` -> (retval, points), detection only, while
    `detectAndDecodeMulti` -> (retval, decoded_info, points, straight). Asking
    `detectMulti` for four values raises ValueError on every call, and the
    surrounding `except` turned that into "no codes here" - so a photo holding
    several codes silently yielded at most one. Try the decoding variant first.
    """
    for name in ("detectAndDecodeMulti", "detectMulti"):
        fn = getattr(detector, name, None)
        if fn is None:
            continue
        try:
            result = fn(gray)
        except Exception:
            continue
        if len(result) < 2:
            continue
        ok = result[0]
        decodes_payloads = len(result) >= 3
        points = result[2] if decodes_payloads else result[1]
        if not ok or points is None:
            return []
        quads: list[tuple[Any, str]] = []
        for i, quad in enumerate(points):
            payload = ""
            if decodes_payloads:
                infos = result[1]
                if i < len(infos) and infos[i]:
                    payload = str(infos[i])
            quads.append((quad.reshape(-1, 2), payload))
        return quads
    return []


def _finder_pattern_count(gray: Any, bbox: BBox) -> int:
    """Verified finder patterns inside `bbox`.

    Kept as a module-level name because the QR tests pin it. It counts real
    1:1:3:1:1 structures rather than merely nested squares: the glyph `回` is
    three nested squares, so a contour-only check scores it as a finder.
    """
    return count_finder_patterns(gray, bbox)


def _decode_cv2(
    arr: Any,
    offset: tuple[int, int],
    bounds: tuple[int, int],
    cfg: QrConfig,
) -> list[QRHit]:
    import cv2

    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY) if arr.ndim == 3 else arr
    detector = cv2.QRCodeDetector()
    shape = gray.shape
    hits: list[QRHit] = []

    for quad, payload in _multi_quads(detector, gray):
        if not _accept_undecoded(gray, _local_bbox(quad, shape), cfg, payload):
            continue
        xs = quad[:, 0] + offset[0]
        ys = quad[:, 1] + offset[1]
        hits.append(
            QRHit(
                payload=payload or None,
                bbox=_clamp_box(xs.min(), ys.min(), xs.max(), ys.max(), bounds),
                decodable=bool(payload),
                symbology="QRCODE",
            )
        )
    if hits:
        return hits

    try:
        payload, points, _ = detector.detectAndDecode(gray)
    except Exception:
        return []
    if points is None:
        return []
    quad = points.reshape(-1, 2)
    if not _accept_undecoded(gray, _local_bbox(quad, shape), cfg, payload):
        return []
    xs = quad[:, 0] + offset[0]
    ys = quad[:, 1] + offset[1]
    return [
        QRHit(
            payload=payload or None,
            bbox=_clamp_box(xs.min(), ys.min(), xs.max(), ys.max(), bounds),
            decodable=bool(payload),
            symbology="QRCODE",
        )
    ]


def _dedupe(hits: list[QRHit], iou_thr: float) -> list[QRHit]:
    """Keep one hit per code when variants or both decoders agree: decodable wins."""
    kept: list[QRHit] = []
    # Some decoders return only a thin successful scanline through a
    # slanted barcode. Prefer the complete footprint for the same payload.
    for hit in sorted(hits, key=lambda h: (h.decodable, h.payload is not None, h.bbox[2] * h.bbox[3]),
                      reverse=True):
        dup = False
        for k in kept:
            if (hit.symbology != "QRCODE" and k.symbology != "QRCODE"
                    and (not hit.decodable or hit.payload == k.payload)):
                x, y, w, h = hit.bbox
                a, b, width, height = k.bbox
                if a <= x and b <= y and x + w <= a + width and y + h <= b + height:
                    dup = True
                    break
            if iou(hit.bbox, k.bbox) >= iou_thr:
                dup = True
                break
        if not dup:
            kept.append(hit)
    return kept


def _expand_for_quiet_zone(roi: Sequence[int], width: int, height: int, cfg: QrConfig) -> BBox:
    """Expand a ROI by the quiet zone before decoding.

    A QR code needs a light margin of about 4 modules. Crop exactly at the module
    boundary and decoders fail, which is precisely what K-09c does when it reuses
    `Detection.bbox`. The expansion therefore lives here, not in the caller, so
    nobody can forget it.

    Margin = ratio of the ROI short side, clamped by an absolute min/max.
    Over-expanding is harmless: returned boxes still sit next to the original ROI
    and the caller decides whether they count as residual.
    """
    x, y, w, h = (int(v) for v in roi)
    short = max(1, min(w, h))
    margin = int(round(short * cfg.quiet_zone_ratio))
    margin = max(cfg.quiet_zone_min_px, min(cfg.quiet_zone_max_px, margin))
    x0 = max(0, x - margin)
    y0 = max(0, y - margin)
    x1 = min(width, x + w + margin)
    y1 = min(height, y + h + margin)
    return (x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def _stripe_candidates(arr: Any, offset: tuple[int, int], bounds: tuple[int, int]) -> list[QRHit]:
    """Locate high-contrast bars with a damaged checksum or a narrow glare gap.

    A text line, a regular grille or a QR grid should not qualify. Require tall
    strokes with aligned ends, a dense series of transitions and varied widths.
    No value or symbology is inferred from geometry.
    """
    import cv2
    import numpy as np

    scale = min(1.0, 1600 / max(arr.shape[:2]))
    if min(arr.shape[:2]) * scale < 24:
        return []
    if scale < 1:
        arr = cv2.resize(arr, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(arr, cv2.COLOR_BGR2GRAY)
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    hits = []
    for strip, box in rectified(gray, binary, scale, offset, bounds):
        shape = (strip.shape[1], strip.shape[0])
        decoded = _decode_pyzbar(strip, 1, (0, 0), shape) if pyzbar_available() else []
        linear = [h for h in decoded if h.symbology in _ONE_D_BARCODES and h.decodable]
        if len(linear) == 1 and linear[0].bbox[2] >= 0.55 * shape[0]:
            hits.append(QRHit(linear[0].payload, box, True, linear[0].symbology))
        elif not decoded and regular_modules(strip):
            hits.append(QRHit(None, box, False, "LINEAR"))
    for rotated, mask in enumerate((binary, binary.T.copy())):
        bars = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((23, 1), np.uint8))
        joined = cv2.morphologyEx(bars, cv2.MORPH_CLOSE, np.ones((1, 35), np.uint8))
        contours, _ = cv2.findContours(joined, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if w < 90 or w < 1.4 * h or w > 12 * h or h < 24:
                continue
            density = np.mean(bars[y:y+h, x:x+w] > 0, axis=0)
            ink = density > 0.85
            if not 0.24 < ink.mean() < 0.73 or np.mean((density > 0.1) & ~ink) > 0.09:
                continue
            edges = np.flatnonzero(np.diff(np.r_[False, ink, False]))
            widths = edges[1::2] - edges[::2]
            if len(widths) < 22 or np.percentile(widths, 85) < 1.6 * np.percentile(widths, 15):
                continue
            # Linear symbols use a shared module width. Random decorative bars
            # can pass all the shape tests above, but their gaps do not fit.
            runs = np.diff(edges)
            module = np.percentile(runs, 20)
            units = runs / module
            aligned = (np.abs(units - np.rint(units)) <= 0.23) & (units >= 0.77) & (units <= 4.23)
            if aligned.mean() < 0.85:
                continue
            if rotated:
                x, y, w, h = y, x, h, w
            left, top = x / scale + offset[0], y / scale + offset[1]
            box = _clamp_box(left, top, left + w / scale, top + h / scale, bounds)
            hits.append(QRHit(None, box, False, "LINEAR"))
    return hits


def detect_qr(image: Any, roi: Sequence[int] | None = None, cfg: QrConfig | None = None) -> list[QRHit]:
    """Detect and decode QR codes / 1D barcodes. Returns [] when nothing is found.

    `roi` is the region of interest; decoding happens on a quiet-zone-expanded
    crop (see `_expand_for_quiet_zone`), while every returned bbox is converted
    back to full-image coordinates.
    """
    cfg = cfg or DEFAULT_CONFIG.qr
    arr = to_bgr(image)
    height, width = arr.shape[:2]
    if arr.size == 0 or height == 0 or width == 0:
        return []

    offset = (0, 0)
    if roi is not None:
        arr, offset = crop(arr, _expand_for_quiet_zone(roi, width, height, cfg))

    bounds = (width, height)
    hits: list[QRHit] = []

    if pyzbar_available():
        for proc, scale in _variants(arr, cfg):
            hits.extend(_decode_pyzbar(proc, scale, offset, bounds))
        hits = _dedupe(hits, cfg.merge_iou)

    # A decoded linear code must not suppress QR fallback on the same image.
    if cv2_available():
        if not any(h.decodable and h.symbology == "QRCODE" for h in hits):
            hits.extend(_decode_cv2(arr, offset, bounds, cfg))
        hits.extend(_stripe_candidates(arr, offset, bounds))
        hits = _dedupe(hits, cfg.merge_iou)

    hits.sort(key=lambda h: (h.bbox[1], h.bbox[0]))
    return hits


def _typed_summary(subtype: str, summary: str | None) -> dict[str, str]:
    """Map the safe summary onto a typed v4 field.

    `qr_wifi` uses `safe_ssid`, everything web-facing uses `safe_domain`. Since v4
    details no longer accept a generic `summary`: the field name itself has to say
    that the value is safe to publish.
    """
    if not summary:
        return {}
    return {"safe_ssid": summary} if subtype == "qr_wifi" else {"safe_domain": summary}


def build_detections(hits: Sequence[QRHit], image_id: str, store: SecretStore | None = None) -> list[Detection]:
    """QRHit -> v4 Detection (kind=qr). Payload goes to the store only.

    When the contract rejects the summary field (for example `localhost` is not a
    valid public domain), degrade to a box-only record instead of dropping the
    batch. The box still tells the user a code is there, which is the part that
    matters for redaction.
    """
    detections: list[Detection] = []
    for i, hit in enumerate(sorted(hits, key=lambda h: (h.bbox[1], h.bbox[0])), start=1):
        det_id = f"det-qr-{i:03d}"
        if not hit.decodable or not hit.payload:
            details: dict[str, Any] = {"decodable": False}
            subtype, risk = ("qr_unknown" if hit.symbology == "QRCODE" else "qr_code"), 1
        elif hit.symbology.upper() != "QRCODE":
            subtype, risk = "qr_code", 1
            details = {"decodable": True}
        else:
            cls = classify(hit.payload)
            subtype, risk = cls.subtype, cls.risk
            details = {"decodable": True, **_typed_summary(subtype, cls.summary)}

        try:
            detection = Detection(
                id=det_id,
                image_id=image_id,
                kind="qr",
                subtype=subtype,
                bbox=hit.bbox,
                detector_score=None,  # neither decoder gives calibrated scores
                risk=risk,
                details=details,
            )
        except ContractError:
            if len(details) <= 1:
                raise
            detection = Detection(
                id=det_id,
                image_id=image_id,
                kind="qr",
                subtype=subtype,
                bbox=hit.bbox,
                detector_score=None,
                risk=risk,
                details={"decodable": True},
            )
        detections.append(detection)
        if store is not None and hit.payload:
            store.put(f"{det_id}:payload", hit.payload)
    return detections
