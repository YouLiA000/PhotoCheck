"""Image helpers shared by the detectors (K-03 / K-05 / K-07).

Coordinate convention: every bbox is `[x, y, width, height]` in integer pixels,
origin at the top-left corner, matching the contract's
`coordinate_space = top_left_pixels`.
"""

from __future__ import annotations

from typing import Any, Sequence

from ..contract import BBox

__all__ = ["to_bgr", "clamp_roi", "resize_long_side", "iou", "union", "crop"]


def on_white(image: Any) -> Any:
    """Render the default review background instead of dropping alpha."""
    from PIL import Image

    if not image.has_transparency_data:
        return image.convert("RGB")
    rgba = image if image.mode == "RGBA" else image.convert("RGBA")
    rendered = Image.new("RGB", rgba.size, "white")
    rendered.paste(rgba, mask=rgba.getchannel("A"))
    return rendered


def to_bgr(image: Any) -> Any:
    """Normalise PIL.Image / ndarray (RGB, BGR, grayscale, RGBA) to BGR uint8."""
    import numpy as np
    from PIL import Image

    if isinstance(image, Image.Image):
        # Pillow's array protocol materializes a full RGB byte string. Pack
        # BGR directly into one destination with bounded temporary strips.
        width, height = image.size
        result = np.empty((height, width, 3), dtype=np.uint8)
        if not width or not height:
            return result
        rows = max(1, 512 * 1024 // width)
        for top in range(0, height, rows):
            bottom = min(height, top + rows)
            with image.crop((0, top, width, bottom)) as tile:
                if tile.mode == "RGB" and not tile.has_transparency_data:
                    raw = tile.tobytes("raw", "BGR")
                else:
                    with on_white(tile) as opaque:
                        raw = opaque.tobytes("raw", "BGR")
            result[top:bottom] = np.frombuffer(raw, np.uint8).reshape(-1, width, 3)
        return result
    else:
        arr = np.asarray(image)
        if arr.ndim == 2:
            arr = np.repeat(arr[:, :, None], 3, axis=2)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = np.asarray(on_white(Image.fromarray(arr)))
        elif arr.ndim == 3 and arr.shape[2] == 3:
            pass
        else:
            raise ValueError(f"unsupported image array shape: {getattr(arr, 'shape', None)}")
    return np.ascontiguousarray(arr[:, :, ::-1])  # RGB -> BGR


class DetectorPixels:
    """One lazy conversion per analysis. No pixels survive in a shared cache."""

    def __init__(self, image: Any) -> None:
        self.image = image
        self._bgr = None

    def full(self) -> Any:
        if self._bgr is None:
            self._bgr = to_bgr(self.image)
            self._bgr.setflags(write=False)
        return self._bgr


def detector_input(image: Any, roi: Sequence[int] | None, *, expand=None):
    """Return BGR pixels, the original offset and full bounds, including for probes."""
    from PIL import Image

    if isinstance(image, DetectorPixels):
        if roi is None:
            pixels = image.full()
            return pixels, (0, 0), (pixels.shape[1], pixels.shape[0])
        image = image.image
    if roi is not None and isinstance(image, Image.Image) and image.width and image.height:
        bounds = image.size
        if expand:
            roi = expand(roi, *bounds)
        x, y, w, h = clamp_roi(roi, *bounds)
        with image.crop((x, y, x + w, y + h)) as tile:
            return to_bgr(tile), (x, y), bounds

    pixels = to_bgr(image)
    bounds = (pixels.shape[1], pixels.shape[0])
    if roi is None or not pixels.size:
        return pixels, (0, 0), bounds
    patch, offset = crop(pixels, expand(roi, *bounds) if expand else roi)
    return patch, offset, bounds


def clamp_roi(roi: Sequence[int], width: int, height: int) -> BBox:
    """Clamp a ROI into the image. Out-of-range or negative input is not an error."""
    x, y, w, h = (int(v) for v in roi)
    x0 = max(0, min(x, width - 1))
    y0 = max(0, min(y, height - 1))
    x1 = max(x0 + 1, min(x + w, width))
    y1 = max(y0 + 1, min(y + h, height))
    return (x0, y0, x1 - x0, y1 - y0)


def crop(arr: Any, roi: Sequence[int]) -> tuple[Any, tuple[int, int]]:
    h, w = arr.shape[:2]
    x, y, bw, bh = clamp_roi(roi, w, h)
    return arr[y : y + bh, x : x + bw], (x, y)


def resize_long_side(arr: Any, long_side: int) -> tuple[Any, float]:
    """Downscale so the long side fits `long_side`. Returns (image, scale)."""
    import cv2

    h, w = arr.shape[:2]
    longest = max(h, w)
    if longest <= long_side:
        return arr, 1.0
    scale = long_side / float(longest)
    size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
    return cv2.resize(arr, size, interpolation=cv2.INTER_AREA), scale


def iou(a: BBox, b: BBox) -> float:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    x0, y0 = max(ax, bx), max(ay, by)
    x1, y1 = min(ax + aw, bx + bw), min(ay + ah, by + bh)
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    total = aw * ah + bw * bh - inter
    return inter / total if total > 0 else 0.0


def union(a: BBox, b: BBox) -> BBox:
    x0 = min(a[0], b[0])
    y0 = min(a[1], b[1])
    x1 = max(a[0] + a[2], b[0] + b[2])
    y1 = max(a[1] + a[3], b[1] + b[3])
    return (x0, y0, x1 - x0, y1 - y0)
