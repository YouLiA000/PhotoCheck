"""业务编排：把「载入 → 检测 → 决定 → 计划 → 处置 → 复检 → 导出」串成一次调用。

这一层是三个人的交汇点，各自贡献一段：

    A  检测器（K-03~K-07）  →  ``analyze_a`` 给出 Detection
    B  载入/处置/复检/导出   →  ``ingest_image`` / ``build_redaction_plan`` / ``process_and_export``
    C  规则、掩码、Decision  →  ``masked_preview`` 口径、勾选语义、交接包格式

**所有路径都相对本文件**，不引用 C 的仓库。这是能在别人电脑上跑起来的前提。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from collections import OrderedDict
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO, Iterable, Mapping

from . import delivery, metadata_review

APP_ROOT = Path(__file__).resolve().parent
VENDOR = APP_ROOT / "vendor"
if str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

from photocheck.contract import build_redaction_plan  # noqa: E402
from photocheck.contract.field_policy import FIELD_NAMES as TEXT_FIELDS  # noqa: E402
from photocheck.core import find_bundled_exiftool, ingest_image, process_and_export  # noqa: E402
from photocheck.core.full_recheck import IOU_MATCH_THRESHOLD  # noqa: E402
from photocheck.core.redaction import expand_bbox  # noqa: E402
from photocheck.detectors import analyze_a  # noqa: E402

SAMPLES_DIR = APP_ROOT / "samples"
SAMPLE_MANIFEST = SAMPLES_DIR / "samples.json"


def _work_root() -> Path:
    """输出目录：优先放在程序同级的 ``work/``（便携，随包走）；
    不可写时退到系统临时目录（装在只读位置也能跑）。"""
    candidates = [APP_ROOT.parent / "work", Path(tempfile.gettempdir()) / "photocheck-work"]
    for path in candidates:
        try:
            # Probe the actual destinations. A fixed probe name can overwrite
            # an existing file or collide with another instance's self-check.
            for directory in (path / "uploads", path / "outputs"):
                directory.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=directory, prefix=".probe-") as probe:
                    probe.write(b"ok")
            return path
        except OSError:
            continue
    return Path(tempfile.mkdtemp(prefix="photocheck-"))


WORK = _work_root()
UPLOADS = WORK / "uploads"
OUTPUTS = WORK / "outputs"
for _p in (UPLOADS, OUTPUTS):
    _p.mkdir(parents=True, exist_ok=True)


def exiftool_path() -> Path | None:
    """Return the bundled ExifTool; ExifTool is mandatory for image processing.

    ``ingest_image`` fails closed when ExifTool is unavailable.  The UI still
    opens so the prerequisite can be diagnosed, but detection, export, and
    metadata verification cannot complete without this executable.
    """
    from photocheck.core.metadata import MetadataScanError, resolve_exiftool

    if not os.environ.get("PHOTOCHECK_EXIFTOOL"):
        bundled = find_bundled_exiftool(APP_ROOT.parent)
        if bundled is not None:
            return bundled
    try:
        return resolve_exiftool()
    except MetadataScanError:
        return None


_EXIFTOOL = exiftool_path()
_DETECTOR_LOCK = threading.Lock()


@dataclass(frozen=True)
class Analysis:
    """一次检测的不可变快照；不同标签页通过 ID 各取各的结果。"""

    id: str
    source_id: str
    path: Path
    descriptor: dict[str, Any]
    detections: tuple[dict[str, Any], ...]
    timings: dict[str, float]
    warnings: tuple[str, ...]
    created_at: float = field(default_factory=time.time)
    source_sha256: str | None = None
    metadata_categories: tuple[str, ...] | None = None


class ExpiredAnalysis(RuntimeError):
    """The original file must be detected again before processing."""


class BatchItemError(ValueError):
    """Index refers to the submitted selection, never the user's filename."""

    def __init__(self, index: int, recovery: str) -> None:
        self.index = index
        self.recovery = recovery
        action = "重新检测" if recovery == "redetect" else "重新生成"
        super().__init__(f"未生成 ZIP，所选第 {index + 1} 张需要{action}并再次确认")


class Session:
    """本机多标签页共享的短期索引，不保存任何检测明文。"""

    def __init__(self, max_analyses: int = 8) -> None:
        self.lock = threading.Lock()
        self.max_analyses = max_analyses
        self.analyses: OrderedDict[str, Analysis] = OrderedDict()
        # Unfinished writes and failed cleanup stay reachable only by cleanup.
        self.outputs: dict[str, Path] = {}
        self.published: dict[str, delivery.Export] = {}
        self.closing: set[str] = set()
        self.latest_revisions: dict[str, int] = {}
        self.decision_fingerprints: dict[str, str] = {}
        # Remember successful removals briefly so a lost HTTP response can be retried.
        self.cleared_ids: OrderedDict[str, None] = OrderedDict()
        self.last_analysis_id: str | None = None
        self.warm = False
        self.warm_warning: str | None = None

    def add(self, analysis: Analysis) -> None:
        with self.lock:
            if analysis.id not in self.analyses and len(self.analyses) >= self.max_analyses:
                oldest = next(iter(self.analyses))
                if not self._cleanup_locked(oldest, preserve_source=analysis.path):
                    raise RuntimeError("旧任务清理失败，请关闭占用文件的程序后重试")
            self.cleared_ids.pop(analysis.id, None)
            self.analyses[analysis.id] = analysis
            self.analyses.move_to_end(analysis.id)
            self.last_analysis_id = analysis.id

    def _active(self, key: str) -> Analysis | None:
        analysis = self.analyses.get(key)
        if key in self.closing or not analysis or analysis.created_at <= time.time() - 86400:
            return None
        return analysis

    def get(self, source_id: str, analysis_id: str | None = None) -> Analysis:
        with self.lock:
            analysis = self._active(analysis_id or self.last_analysis_id or "")
        if analysis is None or analysis.source_id != source_id:
            raise ExpiredAnalysis("检测记录不存在或已过期，请重新检测")
        return analysis

    def set_output(self, analysis_id: str, output: Path) -> None:
        with self.lock:
            if analysis_id not in self.analyses:
                raise RuntimeError("检测记录已过期，请重新检测")
            self.outputs[analysis_id] = output

    def publish(self, analysis_id: str, result: delivery.Export) -> None:
        with self.lock:
            if (analysis_id not in self.analyses or self.outputs.get(analysis_id) != result.image
                    or result.revision != self.latest_revisions.get(analysis_id)):
                raise RuntimeError(delivery.STALE)
            self.published[analysis_id] = result

    def _current(self, key: str) -> delivery.Export:
        result = self.published.get(key)
        if (not result or not self._active(key)
                or self.latest_revisions.get(key) != result.revision):
            raise FileNotFoundError(delivery.STALE)
        return result

    def _requested(self, request: dict) -> delivery.Export:
        key = request.get("analysis_id")
        if not isinstance(key, str) or not key:
            raise delivery.InvalidCopy(delivery.STALE)
        result = self._current(key)
        if result.id != request.get("export_id"):
            raise delivery.InvalidCopy(delivery.STALE)
        return result

    def read_export(self, request: dict, kind: str, *, sink: BinaryIO | None = None) -> tuple[Path, bytes]:
        with self.lock:
            key = request.get("analysis_id")
            if isinstance(key, str) and key and not self._active(key):
                raise ExpiredAnalysis("检测记录不存在或已过期，请重新检测")
            try:
                result = self._requested(request)
                return result.image, result.read(kind, request, sink=sink)
            except FileNotFoundError as exc:
                raise delivery.InvalidCopy(delivery.STALE) from exc

    def write_entry(self, item: dict, index: int, archive: zipfile.ZipFile) -> None:
        with self.lock:
            key = item["analysis_id"]
            if not self._active(key):
                raise BatchItemError(index, "redetect")
            try:
                result = self._requested(item)
                name = f"photo-{index + 1:02d}{result.image.suffix}"
                with archive.open(name, "w") as entry:
                    result.read("download", item, sink=entry)
            except (ValueError, FileNotFoundError) as exc:
                raise BatchItemError(index, "regenerate") from exc

    def revoke(self, analysis_id: str, export_id: str) -> None:
        """A late edit must never revoke a newer result for the same photo."""
        with self.lock:
            current = self.published.get(analysis_id)
            if current and current.id == export_id:
                self.published.pop(analysis_id)

    def accept_revision(self, analysis_id: str, revision: int, fingerprint: str) -> None:
        """Reject a plan older than one already processed for this analysis."""

        with self.lock:
            if analysis_id not in self.analyses:
                raise RuntimeError("检测记录已过期，请重新检测")
            previous = self.latest_revisions.get(analysis_id, 0)
            if revision < previous:
                raise RuntimeError(
                    f"计划版本已过期：当前请求 revision={revision}，"
                    f"已处理到 revision={previous}"
                )
            if revision == previous and self.decision_fingerprints.get(analysis_id) != fingerprint:
                raise RuntimeError("同一版本的处置方案不一致，请更新版本")
            self.decision_fingerprints[analysis_id] = fingerprint
            self.latest_revisions[analysis_id] = revision

    def allocate_revision(self, analysis_id: str, fingerprint: str) -> int:
        """Allocate the server-side plan revision from the current decision set."""

        with self.lock:
            if analysis_id not in self.analyses:
                raise RuntimeError("检测记录已过期，请重新检测")
            previous = self.latest_revisions.get(analysis_id, 0)
            previous_fingerprint = self.decision_fingerprints.get(analysis_id)
            if previous and previous_fingerprint == fingerprint:
                return previous
            revision = max(previous + 1, 1)
            self.latest_revisions[analysis_id] = revision
            self.decision_fingerprints[analysis_id] = fingerprint
            return revision

    def report(self, kind: str, analysis_id: str | None = None) -> Path:
        with self.lock:
            result = self._current(analysis_id or self.last_analysis_id or "")
        path = {"json": result.json_path, "txt": result.txt_path}.get(kind)
        if path is None or not path.is_file():
            raise FileNotFoundError("报告文件已被删除，请重新生成")
        return path

    def output(self, analysis_id: str | None = None) -> Path:
        with self.lock:
            path = self._current(analysis_id or self.last_analysis_id or "").image
        if not path.is_file():
            raise FileNotFoundError("这张图的脱敏副本尚未生成，请先生成")
        return path

    def invalidate_results(self, analysis_id: str, *, expected_export: str | None = None) -> None:
        """A disconnected client can discard only the export it did not receive."""
        with self.lock:
            if expected_export is not None:
                current = self.published.get(analysis_id)
                if current is None or current.id != expected_export:
                    return
            self.published.pop(analysis_id, None)
            output = self.outputs.get(analysis_id)
            if output is not None and not _remove_output_dir(output.parent, output):
                raise RuntimeError("上次导出清理失败，请关闭占用文件的程序后重试")
            self.outputs.pop(analysis_id, None)

    def discard_undelivered_detection(self, analysis_id: str) -> None:
        """A failed /api/detect response never transferred ownership of the upload."""
        with self.lock:
            analysis = self.analyses.get(analysis_id)
            if analysis is not None:
                self._cleanup_locked(analysis_id, preserve_source=analysis.path, remember=False)

    def cleanup(self, analysis_id: str) -> dict[str, bool]:
        with self.lock:
            if analysis_id not in self.analyses:
                # Eviction of a cleanup receipt (or a restart) loses proof of
                # deletion. Never offer the recovery path for a pending cleanup.
                known = analysis_id in self.cleared_ids
                pending = analysis_id in self.closing or analysis_id in self.outputs or analysis_id in self.published
                return {"cleared": False, "already_cleared": known and not pending,
                        "unknown": not known and not pending}
            return {"cleared": self._cleanup_locked(analysis_id)}

    def _cleanup_locked(
        self, analysis_id: str, preserve_source: Path | None = None, *, remember: bool = True,
    ) -> bool:
        """Revoke immediately. Retain cleanup targets on partial failure."""
        analysis = self.analyses[analysis_id]
        self.closing.add(analysis_id)
        self.published.pop(analysis_id, None)
        output = self.outputs.get(analysis_id)
        try:
            if output is not None and not _remove_output_dir(output.parent, output):
                return False
            if analysis.source_id.startswith("upload:") and analysis.path != preserve_source and not any(
                other.id != analysis_id and other.path == analysis.path
                for other in self.analyses.values()
            ):
                for source in (analysis.path, analysis.path.with_suffix(".name")):
                    try:
                        if not _plain_child(source, UPLOADS):
                            return False
                        source.unlink()
                    except FileNotFoundError:
                        continue
        except OSError:
            return False

        self.analyses.pop(analysis_id)
        self.closing.discard(analysis_id)
        self.outputs.pop(analysis_id, None)
        self.latest_revisions.pop(analysis_id, None)
        self.decision_fingerprints.pop(analysis_id, None)
        if self.last_analysis_id == analysis_id:
            self.last_analysis_id = next(reversed(self.analyses), None)
        if remember:
            self.cleared_ids[analysis_id] = None
            if len(self.cleared_ids) > 2 * self.max_analyses:
                self.cleared_ids.popitem(last=False)
        return True

    def clear(self) -> None:
        with self.lock:
            self.analyses.clear()
            self.closing.clear()
            self.cleared_ids.clear()
            self.outputs.clear()
            self.published.clear()
            self.latest_revisions.clear()
            self.decision_fingerprints.clear()
            self.last_analysis_id = None
            self.warm = False
            self.warm_warning = None


SESSION = Session()


# --------------------------------------------------------------------------
# 示例图库与来源解析
# --------------------------------------------------------------------------


def samples() -> list[dict[str, str]]:
    if not SAMPLE_MANIFEST.is_file():
        return []
    data = json.loads(SAMPLE_MANIFEST.read_text(encoding="utf-8"))
    items = []
    for row in data:
        path = SAMPLES_DIR / row["file"]
        if path.is_file():
            items.append({"id": row["id"], "title": row["title"], "hint": row.get("hint", "")})
    return items


UPLOAD_FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp", "BMP": ".bmp"}


def _upload_paths(key: str) -> list[Path]:
    return [UPLOADS / f"{key}{suffix}" for suffix in UPLOAD_FORMATS.values()]


def resolve_source(source_id: str) -> Path:
    """``sample:xxx`` / ``upload:xxx`` → 实际文件路径。"""
    kind, _, key = source_id.partition(":")
    if kind == "sample":
        for row in json.loads(SAMPLE_MANIFEST.read_text(encoding="utf-8")):
            if row["id"] == key:
                path = SAMPLES_DIR / row["file"]
                if path.is_file():
                    return path
        raise FileNotFoundError("示例图不存在")
    if kind == "upload":
        if not re.fullmatch(r"[0-9a-f]{32}", key):
            raise ValueError("上传标识不合法")
        matches = [path for path in _upload_paths(key) if path.is_file() and _plain_child(path, UPLOADS)]
        if len(matches) > 1:
            raise ValueError("上传标识冲突，请重新上传")
        if matches:
            return matches[0]
        raise FileNotFoundError("上传文件不存在或已清除")
    raise ValueError("来源格式不合法")


MAX_IMAGE_PIXELS = 50_000_000


def _validate_image_bytes(payload: bytes) -> str:
    """在落盘前验证真实格式与像素规模，返回可信的 Pillow 格式名。"""
    from PIL import Image, UnidentifiedImageError

    if not payload:
        raise ValueError("不能上传空文件")
    try:
        opened = Image.open(BytesIO(payload))
    except UnidentifiedImageError as exc:
        raise ValueError("无法识别图片；支持 JPG / PNG / WebP / BMP") from exc
    except Image.DecompressionBombError as exc:
        raise ValueError("图片像素过大，已拒绝") from exc
    except (OSError, ValueError) as exc:
        raise ValueError("图片损坏或无法解析") from exc

    with opened:
        image_format = opened.format or ""
        if image_format not in UPLOAD_FORMATS:
            raise ValueError("暂不支持该格式；支持 JPG / PNG / WebP / BMP")
        if opened.width * opened.height > MAX_IMAGE_PIXELS:
            raise ValueError("图片超过 5000 万像素，请先缩小后重试")
        if getattr(opened, "n_frames", 1) != 1:
            raise ValueError("不支持多帧或动态图片")
        try:
            opened.verify()
        except (OSError, ValueError) as exc:
            raise ValueError("图片损坏或无法解析") from exc
    return image_format


def save_upload(filename: str, payload: bytes) -> str:
    """按真实格式保存上传副本，文件名和扩展名均不作为可信输入。"""
    # Keep the existing interface without storing the caller's filename.
    return store_upload(payload)[0]


def store_upload(payload: bytes) -> tuple[str, Path]:
    """Return the private path for rollback. Only the source ID goes to the client."""
    image_format = _validate_image_bytes(payload)
    key = uuid.uuid4().hex
    suffix = UPLOAD_FORMATS[image_format]
    destination = UPLOADS / f"{key}{suffix}"
    stream = destination.open("xb")
    try:
        with stream:
            # Claim our own suffix exclusively first. Concurrent writers of a
            # different format must also see this claim before committing.
            for sibling in [*_upload_paths(key), destination.with_suffix(".name")]:
                if sibling == destination:
                    continue
                try:
                    sibling.lstat()
                except FileNotFoundError:
                    continue
                raise FileExistsError("上传标识冲突，请重新上传")
            if stream.write(payload) != len(payload):
                raise OSError("上传副本写入不完整")
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return f"upload:{key}", destination


# --------------------------------------------------------------------------
# 检测
# --------------------------------------------------------------------------


FIELD_NAMES = {**TEXT_FIELDS, "qr_code": "一维条码"}


def _public_detection(item: dict[str, Any]) -> dict[str, Any]:
    """给前端的精简视图：只要画框和列表需要的字段。

    不能把整个 Detection 丢给前端——``details`` 里虽然有掩码，但保持白名单
    是最省心的做法，免得以后有人往 details 里塞明文。
    """
    details = item.get("details") or {}
    return {
        "id": item["id"],
        "kind": item["kind"],
        "evidence": item.get("evidence"),
        "subtype": item["subtype"],
        "risk": item.get("risk"),
        "bbox": item.get("bbox"),
        "masked_preview": details.get("masked_preview"),
        "field_label": FIELD_NAMES.get(item["subtype"]),
        "basis": details.get("basis"),
        "needs_review": (details.get("needs_review", False)
                         or (item["subtype"] == "qr_code" and details.get("decodable") is False)),
        "idcard_check": details.get("idcard_check"),
        "safe_domain": details.get("safe_domain"),
        "safe_ssid": details.get("safe_ssid"),
        "decodable": details.get("decodable"),
    }


def detect_upload(payload: bytes) -> dict[str, Any]:
    """Do not leave an untracked original if detection fails."""
    source_id, source = store_upload(payload)
    try:
        return detect(source_id)
    except Exception:
        source.unlink(missing_ok=True)
        raise


def detect(source_id: str) -> dict[str, Any]:
    path = resolve_source(source_id)
    started = time.perf_counter()
    with ingest_image(path, exiftool_path=_EXIFTOOL) as ingested:
        descriptor = dict(ingested.descriptor)
        has_transparency = getattr(ingested, "has_transparency", False)
        categories = metadata_review.categories(ingested)
        image_id = descriptor["image_id"]
        with _DETECTOR_LOCK:
            envelope = analyze_a(ingested.image, image_id)
        detections = tuple(dict(d) for d in (*ingested.detections, *envelope.detections))
    elapsed = (time.perf_counter() - started) * 1000

    analysis = Analysis(
        id=uuid.uuid4().hex,
        source_id=source_id,
        path=path,
        descriptor=copy.deepcopy(descriptor),
        detections=copy.deepcopy(detections),
        timings=dict(envelope.timings_ms),
        warnings=tuple(envelope.warnings),
        source_sha256=getattr(ingested, "source_sha256", None),
        metadata_categories=categories,
    )
    SESSION.add(analysis)
    SESSION.warm = True

    actionable = [d for d in detections if d["kind"] != "meta"]
    return {
        "analysis_id": analysis.id,
        "source_id": source_id,
        "image_id": image_id,
        "width": descriptor["width"],
        "height": descriptor["height"],
        "image_url": f"/api/source-image?source={source_id}&analysis={analysis.id}",
        "detections": [_public_detection(d) for d in detections],
        "meta_count": len([d for d in detections if d["kind"] == "meta"]),
        "source_metadata": metadata_review.describe(categories),
        "actionable_count": len(actionable),
        "has_transparency": has_transparency,
        "timings_ms": analysis.timings,
        "total_ms": round(elapsed),
        "warnings": list(analysis.warnings),
    }


# --------------------------------------------------------------------------
# 处置 + 复检 + 导出
# --------------------------------------------------------------------------

METHODS = {"solid", "blur", "mosaic"}


def _clamp_manual_box(box: Any, width: int, height: int) -> tuple[list[int], str]:
    """把前端来的补框校验并钳进图内；非法输入抛 ValueError，让接口返回 400 而非 500。"""
    if not isinstance(box, dict) or "bbox" not in box:
        raise ValueError("补框数据格式不正确")
    raw = box.get("bbox")
    if not isinstance(raw, (list, tuple)) or len(raw) != 4:
        raise ValueError("补框坐标必须是 [x, y, w, h] 四个数字")
    try:
        x, y, w, h = (int(round(float(v))) for v in raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("补框坐标必须是有限数字") from None
    box_method = str(box.get("method") or "solid")
    if box_method not in METHODS:
        raise ValueError("不支持的遮盖方式")
    if w <= 0 or h <= 0:
        raise ValueError("补框宽高必须大于 0")
    ix1, iy1 = max(0, x), max(0, y)
    ix2, iy2 = min(width, x + w), min(height, y + h)
    iw, ih = ix2 - ix1, iy2 - iy1
    if iw < 3 or ih < 3:
        raise ValueError("补框太小或完全落在图外")
    return [ix1, iy1, iw, ih], box_method


# 遮盖余量：引擎给的框是「字的外接矩形」，边缘常常压着半个笔画；
# 不扩就会在底纹上留下残影，看起来像没盖干净。
_PAD_RATIO = 0.08
_PAD_MIN = 3


def _vertical_overlap(a: list[int], b: list[int]) -> float:
    """两个框在竖直方向的重叠占较矮那个的比例。同一行的字应接近 1。"""
    top = max(a[1], b[1])
    bottom = min(a[1] + a[3], b[1] + b[3])
    return max(0, bottom - top) / max(1, min(a[3], b[3]))


def _horizontal_gap(a: list[int], b: list[int]) -> int:
    """水平间隙；有重叠返回 0。"""
    if a[0] + a[2] < b[0]:
        return b[0] - (a[0] + a[2])
    if b[0] + b[2] < a[0]:
        return a[0] - (b[0] + b[2])
    return 0


def _union(a: list[int], b: list[int]) -> list[int]:
    x1, y1 = min(a[0], b[0]), min(a[1], b[1])
    x2 = max(a[0] + a[2], b[0] + b[2])
    y2 = max(a[1] + a[3], b[1] + b[3])
    return [x1, y1, x2 - x1, y2 - y1]


def _prepare_redaction_boxes(
    detections: list[dict[str, Any]], width: int, height: int, selected_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """在构造计划之前调整检测框：**合并被拆开的同一个值**，再统一外扩几个像素。

    为什么必须合并：引擎偶尔把一个号码读成两块（例如 `139-1234-` 与 `5678`），
    逐个遮盖会在中间留一条缝，缝里正好是没盖住的数字。2026-11-08 在实拍面单上
    实测到这条缝——导出图里能直接看到 `-56` 露在外面。

    合并只适用于 kind="text" 的 OCR 文字碎片：二维码、人脸、手动补框都是
    独立整体目标，相邻两个码不能合成一个框，否则只遮盖/保留其中一枚时会连
    另一枚一起误遮，也会让整图重扫把主动保留的码判成计划外发现。

    只考虑勾选的同类手机和证件碎片。新字段均为固定掩码，不能用来判断相同内容。
    保留文字沿用原坐标，便于整图重扫时匹配。二维码保留原有探测余量。
    """
    boxes = [list(d["bbox"]) for d in detections if d.get("bbox")]
    index_map = [i for i, d in enumerate(detections) if d.get("bbox")]
    parent = list(range(len(index_map)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(x: int, y: int) -> None:
        rx, ry = find(x), find(y)
        if rx != ry:
            parent[ry] = rx

    for i in range(len(index_map)):
        di = detections[index_map[i]]
        ci = boxes[i]
        if di.get("subtype") not in {"phone", "idcard"}:
            continue
        if selected_ids is not None and di["id"] not in selected_ids:
            continue
        for j in range(i + 1, len(index_map)):
            dj = detections[index_map[j]]
            if selected_ids is not None and dj["id"] not in selected_ids:
                continue
            cj = boxes[j]
            if di["kind"] != dj["kind"] or di["subtype"] != dj["subtype"]:
                continue
            if _vertical_overlap(ci, cj) < 0.5:
                continue
            mask_i = (di.get("details") or {}).get("masked_preview")
            mask_j = (dj.get("details") or {}).get("masked_preview")
            gap = _horizontal_gap(ci, cj)
            height_min = min(ci[3], cj[3])
            if mask_i and mask_i == mask_j and gap <= 2 * height_min:
                union(i, j)
                continue
            if gap <= 0.6 * height_min and not all(
                mask and "*" in mask and not mask.endswith("*") for mask in (mask_i, mask_j)
            ):
                union(i, j)

    clusters: dict[int, list[int]] = {}
    for i in range(len(index_map)):
        clusters.setdefault(find(i), []).append(i)

    adjusted = [dict(d) for d in detections]
    for members in clusters.values():
        first = detections[index_map[members[0]]]
        if selected_ids is not None and first["kind"] == "text" and first["id"] not in selected_ids:
            continue
        merged = boxes[members[0]]
        for m in members[1:]:
            merged = _union(merged, boxes[m])
        pad_x = max(_PAD_MIN, round(merged[3] * _PAD_RATIO))
        pad_y = max(_PAD_MIN, round(merged[3] * _PAD_RATIO * 0.5))
        x1 = max(0, merged[0] - pad_x)
        y1 = max(0, merged[1] - pad_y)
        x2 = min(width, merged[0] + merged[2] + pad_x)
        y2 = min(height, merged[1] + merged[3] + pad_y)
        final = [x1, y1, max(1, x2 - x1), max(1, y2 - y1)]
        for m in members:
            adjusted[index_map[m]]["bbox"] = final
    return adjusted


def _check_retained_text(detections, chosen, size):
    """Compare the final, padded raster areas against the original retained boxes."""
    rows = list(enumerate((d for d in detections if d.get("bbox")), start=1))
    retained = [(n, d["bbox"]) for n, d in rows if d["id"] not in chosen
                and (d["kind"] == "text" or d["subtype"] == "qr_code")]
    for n, item in rows:
        if item["id"] not in chosen:
            continue
        area = expand_bbox(item["bbox"], size)
        for other, box in retained:
            if _overlap_ratio(box, area) > 0.10:
                raise ValueError(f"第 {n} 项遮盖范围与保留的第 {other} 项重叠，请调整选择或改用手动补框")


def _overlap_ratio(a: list[int], b: list[int]) -> float:
    """以待检查码区为分母，避免小补框遮住一角就被算成覆盖。"""
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2 = min(a[0] + a[2], b[0] + b[2])
    y2 = min(a[1] + a[3], b[1] + b[3])
    if x2 <= x1 or y2 <= y1:
        return 0.0
    inter = (x2 - x1) * (y2 - y1)
    return inter / max(1, a[2] * a[3])


def _bbox_iou(a: list[int], b: list[int]) -> float:
    """交并比，与整图重扫 retained 匹配使用同一口径。"""
    if a[2] <= 0 or a[3] <= 0 or b[2] <= 0 or b[3] <= 0:
        return 0.0
    x1, y1 = max(a[0], b[0]), max(a[1], b[1])
    x2 = min(a[0] + a[2], b[0] + b[2])
    y2 = min(a[1] + a[3], b[1] + b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if not inter:
        return 0.0
    union = a[2] * a[3] + b[2] * b[3] - inter
    return inter / union if union > 0 else 0.0


def _retained_qr_boxes(
    detections: Iterable[Mapping[str, Any]],
    decisions: Iterable[Mapping[str, Any]],
) -> list[list[int]]:
    """提取被当前 retain Decision 明确保留的二维码区域。"""
    detection_by_id = {det["id"]: det for det in detections if det.get("id")}
    boxes: list[list[int]] = []
    for decision in decisions:
        if decision.get("action") != "retain":
            continue
        det = detection_by_id.get(decision.get("finding_id"))
        if not det or det.get("kind") != "qr":
            continue
        bbox = det.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4 and bbox[2] > 0 and bbox[3] > 0:
            boxes.append(list(bbox))
    return boxes


def _matches_one_retained_qr(box: list[int], retained: list[list[int]], matched: set[int]) -> bool:
    matches = [i for i, saved in enumerate(retained) if _bbox_iou(box, saved) >= IOU_MATCH_THRESHOLD]
    if len(matches) != 1 or matches[0] in matched:
        return False
    matched.add(matches[0])
    return True


def _review_decoded_qr(scan, detections, decisions):
    """Keep all unplanned hits. A retained code cannot excuse two decoded hits."""
    if not scan or not scan.get("retained_count") or not isinstance(scan.get("unplanned"), list):
        return scan
    retained = _retained_qr_boxes(detections, decisions)
    matched: set[int] = set()
    extra = []
    for hit in scan.get("detections") or []:
        if hit.get("kind") != "qr" or hit in scan["unplanned"]:
            continue
        if not hit.get("bbox") or not _matches_one_retained_qr(hit["bbox"], retained, matched):
            extra.append(hit)
    if not extra:
        return scan
    return {**scan, "unplanned": [*scan["unplanned"], *extra],
            "unplanned_count": scan["unplanned_count"] + len(extra),
            "retained_count": scan["retained_count"] - len(extra)}


def _find_uncovered_qr_like(
    output_path: Path,
    plan: dict[str, Any],
    *,
    detections: Iterable[Mapping[str, Any]] = (),
    decisions: Iterable[Mapping[str, Any]] = (),
    text_candidates: list[list[int]] | None = None,
) -> tuple[str, list[list[int]]]:
    """独立检查码形。探测失败不能当成没有发现二维码；主动保留的码区不算残留。"""
    try:
        import cv2
        import numpy as np
    except ImportError:
        return "skipped", []
    try:
        from PIL import Image

        # OpenCV's grayscale decode drops alpha, missing codes drawn in opacity alone.
        with Image.open(output_path) as opened:
            if opened.has_transparency_data:
                rgba = opened if opened.mode == "RGBA" else opened.convert("RGBA")
                gray = Image.new("L", rgba.size, 255)
                gray.paste(rgba.convert("L"), mask=rgba.getchannel("A"))
                image = np.asarray(gray)
            else:
                image = cv2.imdecode(np.fromfile(output_path, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None:
            return "failed", []
        detector = cv2.QRCodeDetector()
        ok, points = detector.detectMulti(image)
        if not ok:
            ok, points = detector.detect(image)
    except (OSError, ValueError, cv2.error):
        return "failed", []
    if not ok:
        return "completed", []
    if points is None or not points.size or points.size % 8 or not np.isfinite(points).all():
        return "failed", []
    covered = [item["bbox"] for item in plan.get("items", []) if item.get("bbox")]
    retained = _retained_qr_boxes(detections, decisions)
    found: list[list[int]] = []
    matched: set[int] = set()
    for quad in points.reshape(-1, 4, 2):
        xs = [float(p[0]) for p in quad]
        ys = [float(p[1]) for p in quad]
        box = [int(min(xs)), int(min(ys)), int(max(xs) - min(xs)), int(max(ys) - min(ys))]
        if box[2] <= 0 or box[3] <= 0:
            return "failed", found
        if any(_overlap_ratio(box, c) >= 0.95 for c in covered):
            continue
        if _matches_one_retained_qr(box, retained, matched):
            continue
        if text_candidates is not None:
            from photocheck.detectors.a_engine.core.detect.qr_evidence import separated_text_rows

            try:
                if separated_text_rows(image, box):
                    payload, _ = detector.decode(image, quad.astype(np.float32).reshape(1, 4, 2))
                    if payload == "":
                        text_candidates.append(box)
                        continue
            except (ValueError, cv2.error, UnicodeError):
                # A failed disambiguation cannot relax the existing block.
                pass
        found.append(box)
    return "completed", found


def process(
    source_id: str,
    selected_ids: list[str],
    method: str = "solid",
    manual_boxes: list[dict[str, Any]] | None = None,
    analysis_id: str | None = None,
    revision: int | None = None,
) -> dict[str, Any]:
    if not isinstance(method, str) or method not in METHODS:
        raise ValueError("不支持的遮盖方式")
    if not isinstance(selected_ids, list) or not all(isinstance(x, str) for x in selected_ids):
        raise ValueError("选中项必须是字符串列表")
    if manual_boxes is not None and not isinstance(manual_boxes, list):
        raise ValueError("补框数据必须是列表")
    if revision is not None and (
        isinstance(revision, bool) or not isinstance(revision, int) or revision < 1
    ):
        raise ValueError("revision 必须是大于等于 1 的整数")

    analysis = SESSION.get(source_id, analysis_id)
    if analysis.source_sha256 and not analysis.path.is_file():
        raise ExpiredAnalysis("上传副本不存在，请重新检测")
    descriptor = copy.deepcopy(analysis.descriptor)
    detections = copy.deepcopy(list(analysis.detections))
    path = analysis.path

    actionable = {d["id"] for d in detections if d["kind"] != "meta"}
    chosen = set(selected_ids)
    if not chosen <= actionable:
        raise ValueError("选择的项目不属于本次检测，请重新检测")
    size = descriptor["width"], descriptor["height"]
    detections = _prepare_redaction_boxes(detections, *size, selected_ids=chosen)
    _check_retained_text(detections, chosen, size)

    manual_regions = []
    for index, box in enumerate(manual_boxes or [], start=1):
        bbox, box_method = _clamp_manual_box(box, descriptor["width"], descriptor["height"])
        manual_regions.append({"id": f"manual-{index:03d}", "bbox": bbox, "method": box_method})

    fingerprint_payload = {
        "selected_ids": sorted(chosen),
        "method": method,
        "manual_boxes": manual_regions,
    }
    fingerprint = hashlib.sha256(
        json.dumps(fingerprint_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    if revision is None:
        revision = SESSION.allocate_revision(analysis.id, fingerprint)
    else:
        SESSION.accept_revision(analysis.id, revision, fingerprint)
    SESSION.invalidate_results(analysis.id)

    decisions = [
        {
            "contract_version": "photocheck/v4",
            "record_type": "Decision",
            "finding_id": det["id"],
            # 取消勾选不是「跳过」，而是显式 retain——契约里没有第三种状态
            "action": "redact" if det["id"] in chosen else "retain",
            "revision": revision,
        }
        for det in detections
        if det["kind"] != "meta"
    ]

    out_dir = OUTPUTS / f"run-{uuid.uuid4().hex[:8]}"
    out_dir.mkdir(parents=True, exist_ok=False)

    started = time.perf_counter()
    try:
        SESSION.set_output(analysis.id, out_dir / ".incomplete")
    except Exception:
        # Only the new, empty directory belongs to this attempt.
        out_dir.rmdir()
        raise
    try:
        with ingest_image(path, exiftool_path=_EXIFTOOL) as ingested:
            if analysis.source_sha256 and ingested.source_sha256 != analysis.source_sha256:
                raise ExpiredAnalysis("上传副本已变化，请重新检测")
            plan = build_redaction_plan(
                descriptor,
                detections,
                decisions,
                revision=revision,
                manual_regions=manual_regions,
                method_by_finding={fid: method for fid in chosen},
            )
            result = process_and_export(
                ingested,
                plan,
                output_dir=out_dir,
                detections=detections,
                decisions=decisions,
                exiftool_path=_EXIFTOOL,
                run_full_recheck=True,
            )
        output = Path(result.export.output_path)
        if output.parent != out_dir or not output.is_file():
            raise ValueError("副本写入失败，请重新生成")
        SESSION.set_output(analysis.id, output)
        return _complete_export(analysis, plan, decisions, detections, result, output, started)
    except Exception:
        SESSION.invalidate_results(analysis.id)
        raise


def _complete_export(analysis, plan, decisions, detections, result, output, started):
    """Publish only after all probes and both report writes have succeeded."""
    with output.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if digest != result.export.output_sha256:
        raise ValueError(delivery.CHANGED)
    text_candidates = []
    qr_status, qr_boxes = _find_uncovered_qr_like(
        output, plan, detections=detections, decisions=decisions, text_candidates=text_candidates
    )
    verification = result.verification or {}
    verified = (_EXIFTOOL is not None
                and getattr(result, "metadata_verified_sha256", None) == result.export.output_sha256)
    actions = {d["finding_id"]: d["action"] for d in decisions}
    report = {
        "analysis_id": analysis.id,
        "metadata": metadata_review.comparison(analysis.metadata_categories, verified),
        "fields": [
            {"id": item["id"], "subtype": item["subtype"], "bbox": list(item["bbox"]),
             "action": actions[item["id"]], "needs_review": _public_detection(item)["needs_review"]}
            for item in analysis.detections if item["subtype"] in FIELD_NAMES
        ],
        "region_state": verification.get("disposal_state"),
        "checks": verification.get("checks", []),
        "residuals": verification.get("residuals", []),
        "full_recheck": _review_decoded_qr(result.full_recheck, detections, decisions),
        "qr_probe_status": qr_status,
        "undecoded_qr": qr_boxes,
        "qr_text_candidates": text_candidates,
        "export": {
            "name": output.name,
            "sha256": result.export.output_sha256,
            "source_sha256": result.export.source_sha256,
            "source_format": result.export.source_format,
            "has_transparency": getattr(result.export, "has_transparency", False),
            "pixel_mean_abs_diff": round(float(result.export.pixel_mean_abs_diff), 4),
        },
        "plan_items": len(plan.get("items", [])),
        # 第三层评测必须裁真正的 RedactionPlan，而不是重新猜 Detection bbox。
        # 这里只暴露区域身份、坐标和方式，不包含任何原文或 payload。
        "plan_regions": [
            {
                "id": item["id"],
                "finding_id": item["finding_id"],
                "bbox": list(item["bbox"]),
                "method": item["method"],
            }
            for item in plan.get("items", [])
        ],
        "decisions": {action: sum(d["action"] == action for d in decisions)
                      for action in ("redact", "retain")},
        "manual_regions": sum(item["finding_id"] is None for item in plan.get("items", [])),
        "plan_revision": plan["revision"],
        "elapsed_ms": round((time.perf_counter() - started) * 1000),
        "warnings": [*analysis.warnings, *(result.full_recheck or {}).get("warnings", [])],
        "output_path": str(output),
        "exiftool": _EXIFTOOL is not None,
    }
    report.update(delivery.decide(report, analysis.descriptor["image_id"], verification))
    files = _write_reports(output.parent, report, analysis.descriptor)
    snapshot = delivery.Export.capture(report, output, files)
    SESSION.publish(analysis.id, snapshot)
    query = f"analysis={analysis.id}&export_id={snapshot.id}"
    report["export_id"] = snapshot.id
    report["output_url"] = f"/api/preview?{query}" if snapshot.mode != "blocked" else None
    report["reports"] = {
        "json": f"/api/report?kind=json&{query}",
        "txt": f"/api/report?kind=txt&{query}",
    }
    return report


def _write_reports(out_dir: Path, report: dict[str, Any], descriptor: dict[str, Any]) -> dict[str, Path]:
    """把这份处置结果写成两份文件，和脱敏图放在同一个目录。

    **为什么要落盘**：截图不能当凭证。用户把图片和报告一起交出去（交给同事、交给客服、
    作为投诉证据），别人才可能核对"擦了什么、验到哪一步"。只存在浏览器里的数字，
    关掉窗口就没了。
    """
    # Only portable evidence belongs in shared reports. Keep local paths in memory.
    fields = (
        "disposal_state", "checks", "residuals", "full_recheck", "export",
        "plan_items", "plan_regions", "decisions", "manual_regions", "plan_revision",
        "elapsed_ms", "warnings", "qr_probe_status", "undecoded_qr", "qr_text_candidates", "exiftool",
        "region_state", "delivery", "metadata", "fields",
    )
    payload = {key: report[key] for key in fields if key in report}
    payload["image"] = {
        "image_id": descriptor.get("image_id"),
        "width": descriptor.get("width"),
        "height": descriptor.get("height"),
        "source_format": descriptor.get("source_format"),
    }
    payload["generated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    json_path = out_dir / "report.json"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    state = {"passed": "本次计划中待处理区域未发现残留", "pending": "部分待确认",
             "failed": "未通过", "not_applicable": "无需处置"}.get(
        str(payload.get("disposal_state")), str(payload.get("disposal_state")))
    lines = [
        "PhotoCheck 处置报告",
        "=" * 40,
        f"生成时间：{payload['generated_at']}",
        f"图片：{payload['image'].get('image_id')}　"
        f"{payload['image'].get('width')}×{payload['image'].get('height')}",
        f"处置状态：{state}",
        f"计划版本：{payload.get('plan_revision', '—')}",
        "交付条件：" + {"ready": "可保存副本", "confirm": "须人工核对后确认",
                        "blocked": "暂停交付"}.get(payload.get("delivery", {}).get("mode"), "未记录"),
        *[f"  {reason}" for reason in payload.get("delivery", {}).get("reasons", [])],
        "",
        "计划",
        "-" * 40,
        f"  区域 {payload['plan_items']} 个"
        f"（擦 {payload['decisions']['redact']} 项 / 留 {payload['decisions']['retain']} 项）",
        f"  手动补框 {payload['manual_regions']} 个",
        *[f"  {FIELD_NAMES[row['subtype']]}　{'遮盖' if row['action'] == 'redact' else '保留'}"
          f"　原图位置 {row['bbox']}" + ("　待判断" if row["needs_review"] else "")
          for row in payload.get("fields", [])],
        "",
        *metadata_review.text_lines(payload.get("metadata", {})),
        "",
        "逐区域复检",
        "-" * 40,
    ]
    method_label = {"a_ocr_probe": "文字复检", "a_qr_probe": "码区复检",
                    "a_face_probe": "人脸复检", "solid_black_region": "纯色块复核",
                    "solid_black_region_structural_only": "纯色块结构复核（语义未验证）",
                    "semantic_verifier_pending": "语义待确认"}
    status_label = {"passed": "本区域未发现残留", "pending": "待确认", "failed": "未通过",
                    "not_applicable": "需人工确认", "not_run": "未执行"}
    for check in payload.get("checks", []):
        region = str(check.get("region_id", "")).replace("redact:", "")
        lines.append(
            f"  {region:<20} {method_label.get(check.get('method'), check.get('method'))}"
            f"　{status_label.get(check.get('status'), check.get('status'))}"
        )
    if not payload.get("checks"):
        lines.append("  （缺少区域复检记录）" if payload["plan_items"] else "  （无计划区域，仅清除元数据）")

    fr = payload.get("full_recheck") or {}
    lines += [
        "",
        "整图重扫",
        "-" * 40,
        f"  总检出 {len(fr.get('detections') or [])} 项　"
        f"主动保留匹配 {fr.get('retained_count', 0)} 项　"
        f"计划外残留 {fr.get('unplanned_count', '—')} 项",
        f"  残留明细 {len(payload.get('residuals') or [])} 项",
    ]
    if any(item.get("kind") == "qr" for item in fr.get("unplanned", [])):
        lines.append("  整图重扫发现计划外二维码，请补框后重新生成。")
    if payload.get("qr_probe_status") in {"failed", "skipped"}:
        lines.append("  二维码形状检查未完成，请人工检查整图。")
    if payload.get("warnings"):
        lines.append(f"  检测器有 {len(payload['warnings'])} 条提示，请人工复核。")
    for box in payload.get("qr_text_candidates", []):
        lines.append(f"  疑似多行文字，需人工核对是否含二维码　位置 {box}")
    if payload.get("undecoded_qr"):
        lines.append(f"  ⚠ 有 {len(payload['undecoded_qr'])} 处二维码形状未被遮盖（需人工确认）")
    lines += [
        "",
        "导出",
        "-" * 40,
        f"  文件：{payload['export']['name']}",
        f"  SHA-256：{payload['export']['sha256']}",
        f"  原图 SHA-256：{payload['export']['source_sha256']}（未修改）",
        f"  改动像素均值：{payload['export']['pixel_mean_abs_diff']}",
        "",
        "说明：报告只陈述本次可验证的范围，不等于「这张图绝对安全」。",
    ]
    txt_path = out_dir / "report.txt"
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    return {"json": json_path, "txt": txt_path}


def write_batch_zip(items: list[dict[str, Any]], stream: BinaryIO) -> None:
    """Write only reviewed exports, checking the bytes while copying to a temporary ZIP."""
    if not isinstance(items, list) or not 1 <= len(items) <= SESSION.max_analyses:
        raise ValueError("请选择本批次中已确认的副本")
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("无效的批次记录")
        key = item.get("analysis_id")
        if not isinstance(key, str) or not key or key in seen:
            raise ValueError("检测记录为空或重复")
        seen.add(key)
    start = stream.tell()
    try:
        with zipfile.ZipFile(stream, "w") as archive:
            for index, item in enumerate(items):
                SESSION.write_entry(item, index, archive)
    except Exception:
        # Never leave a usable partial archive, even if the last digest failed.
        stream.seek(start)
        stream.truncate()
        raise


def output_image(analysis_id: str | None = None) -> Path:
    return SESSION.output(analysis_id)


def report_file(kind: str, analysis_id: str | None = None) -> Path:
    return SESSION.report(kind, analysis_id)


def reveal_in_explorer(request: dict) -> None:
    path, _ = SESSION.read_export(request, "reveal")
    if not hasattr(os, "startfile"):
        raise RuntimeError("当前系统无法打开文件夹")
    os.startfile(str(path.parent))  # noqa: S606 - validated local output directory


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_link(path: Path) -> bool:
    info = path.lstat()
    return bool(stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _plain_child(path: Path, parent: Path) -> bool:
    """Refuse links and Windows reparse points, even those inside work/."""
    return (path.parent == parent and not _is_link(parent) and not _is_link(path)
            and _is_within(path, parent))


_OUTPUT_NAME = re.compile(r"photocheck-[0-9a-f]{32}\.(jpg|png)")


def _orphan_report(path: Path) -> bool:
    """A generic filename in an old folder is insufficient proof of ownership."""
    if path.name == "report.txt":
        with path.open("rb") as stream:
            return stream.read(128).startswith("PhotoCheck 处置报告".encode())
    if path.name == "report.json" and path.stat().st_size < 8 * 1024 * 1024:
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            return ("plan_revision" in report and "image" in report
                    and bool(_OUTPUT_NAME.fullmatch(report["export"]["name"])))
        except (ValueError, KeyError, TypeError):
            pass
    return False


def _remove_output_dir(directory: Path, tracked: Path | None = None, *, cutoff=None) -> bool:
    """Delete known files only. Keep foreign files, subdirectories and links."""
    try:
        if not _plain_child(directory, OUTPUTS) or not directory.is_dir():
            return False
        for path in directory.iterdir():
            if not _plain_child(path, directory) or not path.is_file():
                if path == tracked or path.name in {"report.json", "report.txt"}:
                    return False
                continue
            if tracked is None:
                if cutoff is None or path.stat().st_mtime >= cutoff:
                    continue
                if not _OUTPUT_NAME.fullmatch(path.name) and not _orphan_report(path):
                    continue
            elif tracked.name == ".incomplete":
                if not _OUTPUT_NAME.fullmatch(path.name):
                    continue
            elif path != tracked and path.name not in {"report.json", "report.txt"}:
                continue
            path.unlink(missing_ok=True)
        if not any(directory.iterdir()):
            directory.rmdir()
        return True
    except FileNotFoundError:
        return not directory.exists()
    except (OSError, ValueError):
        return False


def cleanup_analysis(analysis_id: str) -> dict[str, bool]:
    """清除一次任务的上传副本与导出目录，绝不触碰原图或示例。"""
    return SESSION.cleanup(analysis_id)


def purge_stale_work(max_age_hours: int = 24) -> int:
    """Delete stale local uploads and run directories after the retention window.

    The browser UI needs the source and current output while a tab is open, so
    files cannot be deleted immediately after processing. A bounded local
    retention window prevents raw uploads and exported reports from accumulating
    indefinitely across runs.
    """

    if isinstance(max_age_hours, bool) or not isinstance(max_age_hours, int) or max_age_hours < 1:
        raise ValueError("max_age_hours must be a positive integer")
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    with SESSION.lock:
        for key, record in list(SESSION.analyses.items()):
            # Retry a requested removal even if the tab that requested it
            # disconnected before receiving the result. Live tasks keep their TTL.
            if (key in SESSION.closing or record.created_at <= cutoff) and SESSION._cleanup_locked(key):
                removed += 1
        # A blocked cleanup must remain retryable. The sweep also must not
        # remove an upload that is still shared by a second analysis.
        live = {a.path for a in SESSION.analyses.values()}
        live.update(path.with_suffix(".name") for path in list(live))
        live.update(path.parent for path in SESSION.outputs.values())
        for base in (UPLOADS, OUTPUTS):
            if not base.is_dir() or _is_link(base):
                continue
            for child in base.iterdir():
                try:
                    if child in live or not _plain_child(child, base) or child.stat().st_mtime >= cutoff:
                        continue
                    if base == UPLOADS and child.is_file() and re.fullmatch(
                        r"[0-9a-f]{32}\.(jpg|png|webp|bmp|name)", child.name
                    ):
                        child.unlink()
                        removed += 1
                    elif base == OUTPUTS and re.fullmatch(r"run-[0-9a-f]{8}", child.name):
                        if _remove_output_dir(child, cutoff=cutoff) and not child.exists():
                            removed += 1
                except OSError:
                    continue
    return removed


# --------------------------------------------------------------------------
# 预热：第一次检测要加载 OCR / 人脸模型，演示时前 5 秒不能是「点了没反应」
# --------------------------------------------------------------------------


def warm_up() -> None:
    SESSION.warm_warning = None
    try:
        from PIL import Image

        # Warm with a representative full-size sample. A tiny blank image loads
        # the models but leaves the first real-size OCR graph build on the first
        # user request, which was observed as a 20+ second stall.
        image_path = SAMPLES_DIR / "demo-01.jpg"
        with Image.open(image_path) as source:
            image = source.convert("RGB")
        with _DETECTOR_LOCK:
            analyze_a(image, "warmup")
        SESSION.warm = True
    except Exception as exc:  # noqa: BLE001 - 预热失败不影响主流程
        SESSION.warm_warning = f"预热失败：{type(exc).__name__}"


def status() -> dict[str, Any]:
    from photocheck.detectors import a_detector_status

    try:
        detectors = dict(a_detector_status())
    except Exception as exc:  # noqa: BLE001
        detectors = {"error": type(exc).__name__}
    return {
        "warm": SESSION.warm,
        "warm_warning": SESSION.warm_warning,
        "exiftool": _EXIFTOOL is not None and Path(_EXIFTOOL).is_file(),
        "detectors": detectors,
        "work": str(WORK),
    }
