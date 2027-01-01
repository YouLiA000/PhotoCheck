"""Rectify small groups of parallel bars before asking the existing decoders."""

from __future__ import annotations


def _strips(binary):
    """Propose aligned runs. Geometry alone never constitutes a detection."""
    import cv2
    import numpy as np

    # Keep work bounded on noisy, high-resolution photos. Each component is
    # considered only once per angle bucket and only similar heights can mix.
    contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    candidates = []
    for c in contours:
        if len(c) < 4 or cv2.arcLength(c, True) < 40:
            continue
        (cx, cy), (w, h), angle = cv2.minAreaRect(c)
        if h < w:
            angle += 90
            w, h = h, w
        if h < 21 or w < 0.6 or h < 3.5 * w or cv2.contourArea(c) < 0.52 * w * h:
            continue
        angle = (angle + 90) % 180 - 90
        if abs(angle) > 87:
            angle %= 180
        candidates.append((cx, cy, h, angle, c))
    # Fixed angle bins can split a single symbol at e.g. 14.99/15.01
    # degrees. Group by measured direction instead of rounded bin number.
    candidates.sort(key=lambda bar: bar[3])
    buckets = []
    for bar in candidates:
        if not buckets or bar[3] - buckets[-1][0][3] > 5:
            buckets.append([])
        buckets[-1].append(bar)
    for bars in buckets:
        if not 18 <= len(bars) <= 2048:
            continue
        radians = np.deg2rad(np.median([b[3] for b in bars]))
        axis = np.array([np.cos(radians), np.sin(radians)])
        normal = np.array([-axis[1], axis[0]])
        centers = np.array([bar[:2] for bar in bars])
        along, across = centers @ axis, centers @ normal
        heights = np.array([b[2] for b in bars])
        used = np.zeros(len(bars), bool)
        for i in np.argsort(along):
            if used[i]:
                continue
            size = heights[i]
            row = (~used & (abs(across - across[i]) < 0.13 * size)
                   & (abs(heights - size) < 0.22 * size))
            used |= row
            idx = np.flatnonzero(row)
            if idx.size < 18:
                continue
            idx = idx[np.argsort(along[idx])]
            # Separate neighbouring labels even if their bars line up.
            steps = np.diff(along[idx])
            for group in np.split(idx, np.flatnonzero(steps > 3.3 * np.median(steps)) + 1):
                if group.size < 18:
                    continue
                points = np.vstack([bars[j][4] for j in group]).reshape(-1, 2)
                rect = cv2.minAreaRect(points)
                short, long = sorted(rect[1])
                if short >= 20 and 1.35 * short < long < 13 * short:
                    yield cv2.boxPoints(rect)


def regular_modules(strip) -> bool:
    """Require many varied bars and gaps sharing a module, even without a payload."""
    import cv2
    import numpy as np

    # Subpixel edge positions matter after deskewing 2-3 pixel-wide bars.
    profile = strip[9:-9].mean(axis=0, keepdims=True).astype(np.uint8)
    profile = cv2.resize(profile, None, fx=5, fy=1, interpolation=cv2.INTER_CUBIC)
    _, binary = cv2.threshold(profile, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    ink = binary[0] > 0
    runs = np.diff(np.flatnonzero(np.diff(np.r_[False, ink, False])))
    widths = runs[::2]
    if len(widths) < 22 or not 0.18 < ink.mean() < 0.7:
        return False
    if np.percentile(widths, 85) < 1.6 * np.percentile(widths, 15):
        return False
    base = np.percentile(runs, 20)
    for module in np.linspace(0.85 * base, 1.15 * base, 13):
        units = runs / module
        aligned = (np.abs(units - np.rint(units)) <= 0.2) & (units >= 0.8) & (units <= 4.2)
        if aligned.mean() >= 0.90:
            return True
    return False


def rectified(gray, binary, scale, offset, bounds):
    """Yield a front-facing strip with a quiet zone and its original pixel box."""
    import cv2
    import numpy as np

    for i, corners in enumerate(_strips(binary)):
        if i >= 16:
            break
        a, b, c, d = corners
        if np.linalg.norm(a - b) < np.linalg.norm(a - d):
            a, b, d = b, c, a
        w, h = round(float(np.linalg.norm(a - b))) + 1, round(float(np.linalg.norm(a - d))) + 1
        margin = max(16, w // 9)
        matrix = cv2.getAffineTransform(np.float32([a, b, d]), np.float32([
            [margin, 6], [margin + w - 1, 6], [margin, h + 5],
        ]))
        strip = cv2.warpAffine(gray, matrix, (w + 2 * margin, h + 12), borderValue=255)
        strip[:, :margin] = strip[:, -margin:] = 255
        left, top = np.maximum(0, np.floor((corners.min(axis=0) - 2) / scale) + offset).astype(int)
        right, bottom = np.minimum(bounds, np.ceil((corners.max(axis=0) + 3) / scale) + offset).astype(int)
        yield strip, (int(left), int(top), int(right - left), int(bottom - top))
