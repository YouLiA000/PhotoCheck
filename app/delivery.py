"""One delivery decision and one immutable file identity per completed export."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, BinaryIO

STALE = "副本已过期或已清除，请重新生成"
CHANGED = "副本或报告已变化，请重新生成"


class InvalidCopy(ValueError):
    """A new export is required. Retrying or confirming cannot repair this copy."""


def decide(report: dict[str, Any], image_id: str, verification: dict) -> dict[str, Any]:
    """Keep the v4 region state separate from the user-facing overall result."""
    from photocheck.contract import compute_disposal_state

    state = report["region_state"]
    scan = report.get("full_recheck") or {}
    hits = scan.get("unplanned")
    checks = report["checks"]
    regions = report["plan_regions"]
    expected = {item["id"] for item in regions}
    reasons = []

    if (verification.get("image_id") != image_id
            or verification.get("plan_revision") != report["plan_revision"]
            or len(checks) != len(regions) or len(expected) != len(regions)
            or {c.get("region_id") for c in checks} != expected
            or any(c.get("status") not in {"passed", "failed", "not_run", "not_applicable"}
                   for c in checks)
            or state != compute_disposal_state({"items": regions}, checks)):
        state = "failed"
        reasons.append("区域复检记录不完整或不一致，请重新生成")
    elif state == "failed":
        reasons.append("复检未通过，请检查遮盖范围并重新生成")

    if (scan.get("image_id") != image_id or not isinstance(hits, list)
            or not isinstance(scan.get("warnings"), list)
            or not isinstance(scan.get("detections"), list)
            or scan.get("unplanned_count") != len(hits)
            or scan.get("retained_count") != len(scan["detections"]) - len(hits)
            or len(scan["detections"]) < len(hits)):
        reasons.append("整图重扫结果不完整，请重新生成")
    if report["undecoded_qr"] or any(item.get("kind") == "qr" for item in hits or []):
        state = "failed"
        reasons.append("发现计划外二维码或未遮盖的码区，请补框后重新生成")
    elif report["qr_probe_status"] != "completed" or report["undecoded_qr"] != []:
        reasons.append("二维码形状检查未完成，请重新生成")
    if any(hit.get("contract_version") in {"photocheck/v4.1", "photocheck/v4.2", "photocheck/v4.3"}
           for hit in hits or []):
        state = "failed"
        reasons.append("整图重扫发现计划外敏感字段，请核对位置并补框后重新生成")
    if not report["exiftool"]:
        reasons.append("请恢复 ExifTool 后重新生成")
    else:
        metadata = report.get("metadata") or {}
        if (metadata.get("status") != "verified" or metadata.get("output") != []
                or not isinstance(metadata.get("source"), list)):
            reasons.append("元数据核验记录不完整，请重新检测并生成副本")

    blocked = bool(reasons)
    if report.get("qr_text_candidates"):
        reasons.append("疑似码区呈多行文字，请对照检测图确认是否含二维码")
    if not blocked:
        if state == "pending":
            reasons.append("部分区域需要人工复核")
        if hits:
            reasons.append("整图重扫有计划外发现")
        if report["warnings"]:
            reasons.append("部分检测能力受限")
        if report.get("export", {}).get("has_transparency"):
            reasons.append("副本含透明区域，请切换深浅底色核对")
    if reasons and state != "failed":
        state = "pending"
    if report["decisions"]["retain"]:
        reasons.append("有主动保留的内容")
    if any(row["action"] == "retain" and row["needs_review"] for row in report.get("fields", [])):
        reasons.append("仍有待判断的字段或条码未遮盖，请核对原图和副本")
    mode = "blocked" if blocked else "confirm" if reasons else "ready"
    return {"disposal_state": state, "delivery": {"mode": mode, "reasons": reasons}}


def _read(path: Path, digest: str, *, collect: bool, sink: BinaryIO | None = None) -> bytes:
    """Verify the exact bytes collected or copied. The sink must remain private until success."""
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError(STALE)
    data = b""
    if collect:
        data = path.read_bytes()
        actual = hashlib.sha256(data)
    else:
        actual = hashlib.sha256()
        with path.open("rb") as source:
            for block in iter(lambda: source.read(256 * 1024), b""):
                actual.update(block)
                if sink is not None:
                    if sink.write(block) != len(block):
                        raise OSError("副本写入不完整")
    if actual.hexdigest() != digest:
        raise InvalidCopy(CHANGED)
    return data


@dataclass(frozen=True)
class Export:
    """A fresh ID distinguishes retries even for identical pixels and revisions."""

    id: str
    revision: int
    mode: str
    image: Path
    sha256: str
    json_path: Path
    json_sha256: str
    txt_path: Path
    txt_sha256: str

    @classmethod
    def capture(cls, report: dict, image: Path, files: dict[str, Path]) -> Export:
        return cls(
            uuid.uuid4().hex, report["plan_revision"], report["delivery"]["mode"],
            image, report["export"]["sha256"],
            files["json"], hashlib.sha256(files["json"].read_bytes()).hexdigest(),
            files["txt"], hashlib.sha256(files["txt"].read_bytes()).hexdigest(),
        )

    def read(self, kind: str, request: dict, *, sink: BinaryIO | None = None) -> bytes:
        if kind in {"download", "reveal"}:
            if (type(request.get("revision")) is not int or request["revision"] != self.revision
                    or request.get("sha256") != self.sha256):
                raise InvalidCopy(STALE)
            if self.mode == "confirm" and request.get("confirmed") is not True:
                raise ValueError("请先核对当前副本并明确确认")
        if kind not in {"txt", "json"} and self.mode not in {"ready", "confirm"}:
            raise ValueError("本次结果无法交付，请查看报告并重新生成")
        # Check the exact bytes returned to the caller. Never reopen a path
        # after verification to serve a possibly different file.
        evidence = _read(self.json_path, self.json_sha256, collect=kind == "json")
        text = _read(self.txt_path, self.txt_sha256, collect=kind == "txt")
        # A review-only preview must never put the full copy in the response
        # stream, even temporarily. A sink is private until every digest passes.
        review = kind == "preview" and self.mode == "confirm"
        transfer = kind == "download" or (kind == "preview" and not review)
        image = _read(
            self.image, self.sha256, collect=review or (transfer and sink is None),
            sink=sink if transfer else None,
        )
        if kind == "json":
            return evidence
        if kind == "txt":
            return text
        if review:
            from PIL import Image

            with Image.open(BytesIO(image)) as opened:
                opened.thumbnail((1600, 1600))
                preview = BytesIO()
                # Keep alpha for the two review backgrounds. Rebuild the preview
                # without copying the export's metadata or returning its bytes.
                if opened.mode == "RGBA":
                    pixels = Image.new("RGBA", opened.size)
                    pixels.paste(opened)
                    pixels.save(preview, "PNG")
                else:
                    opened.convert("RGB").save(preview, "JPEG", quality=90)
                if sink is not None:
                    if sink.write(preview.getbuffer()) != preview.tell():
                        raise OSError("预览写入不完整")
                    return b""
                return preview.getvalue()
        return image
