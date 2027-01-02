"""K-09 structural, metadata and detector-backed content verification."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import numpy as np
from PIL import Image

from photocheck.contract import build_verification_report, validate_records

from ._pixels import tiles
from .ingest import IngestedImage
from .metadata import MetadataScanError, metadata_residual_tags, read_metadata
from .redaction import AppliedRegion, RedactedImage, expand_bbox


class VerificationError(ValueError):
    """Raised when a final output fails a deterministic safety check."""


ContentProbe = Callable[..., Mapping[str, Any]]


def verify_redacted_export(
    ingested: IngestedImage,
    output_path: str | os.PathLike[str],
    plan: Mapping[str, Any],
    redacted: RedactedImage,
    *,
    detections: Iterable[Mapping[str, Any]] = (),
    decisions: Iterable[Mapping[str, Any]] = (),
    exiftool_path: str | os.PathLike[str] | None = None,
    content_probe: ContentProbe | None = None,
    expected_sha256: str | None = None,
    release_redacted: bool = False,
) -> dict[str, Any]:
    """Verify the file. Only the owning pipeline may release its temporary canvas."""

    detections = [dict(detection) for detection in detections]
    decisions = [dict(decision) for decision in decisions]
    descriptor = ingested.descriptor
    try:
        validate_records([descriptor, *detections, *decisions, dict(plan)])
    except Exception as exc:
        raise VerificationError(f"invalid workflow records: {exc}") from exc
    if redacted.image_id != descriptor["image_id"] or redacted.plan_revision != plan["revision"]:
        raise VerificationError("redacted image revision does not match the plan")
    if len(redacted.applied_regions) != len(plan["items"]):
        raise VerificationError("missing applied regions")

    path = Path(output_path)
    try:
        with Image.open(path) as output:
            output.load()
            if output.size != ingested.image.size:
                raise VerificationError("final output dimensions differ from the working image")
            expected_format = "JPEG" if ingested.source_format == "JPEG" else "PNG"
            if output.format != expected_format or output.mode != ingested.image.mode:
                raise VerificationError("final output format or channels changed")
            for item, region in zip(plan["items"], redacted.applied_regions, strict=True):
                if (region.id != item["id"] or region.finding_id != item["finding_id"]
                        or region.method != item["method"] or region.source_bbox != tuple(item["bbox"])
                        or region.applied_bbox != expand_bbox(item["bbox"], output.size)):
                    raise VerificationError("applied region does not match the plan")
                if region.method == "solid":
                    # Lossless files admit no holes, including at the padded edges.
                    # JPEG needs exact coverage before compression and a tolerant
                    # check on the actual file, independently of content probes.
                    exact = output if output.format == "PNG" else redacted.image
                    if not _opaque_black(exact, region.applied_bbox):
                        raise VerificationError("incomplete solid redaction")
                    if (output.format == "JPEG" and region.finding_id is not None
                            and not _solid_interior(output, region.applied_bbox)):
                        raise VerificationError("invalid solid JPEG redaction")
            try:
                metadata = read_metadata(
                    path, exiftool_path=exiftool_path, expected_sha256=expected_sha256,
                )
                if metadata_residual_tags(metadata):
                    raise MetadataScanError("final output still contains content metadata")
            except MetadataScanError as exc:
                raise VerificationError("final metadata scan failed") from exc

            # JPEG coverage needs the pre-encoding canvas above. All content
            # probes below must use the decoded final file, never that canvas.
            if release_redacted:
                redacted.close()
            probe = content_probe or _default_content_probe
            checks = [
                _verify_region(output, region, detections, probe)
                for region in redacted.applied_regions
            ]
    except VerificationError:
        raise
    except (OSError, ValueError) as exc:
        raise VerificationError("final output is not a readable image") from exc

    return build_verification_report(
        descriptor,
        plan,
        detections,
        decisions,
        checks,
    )


def _verify_region(
    output: Image.Image | str | os.PathLike[str],
    region: AppliedRegion,
    detections: list[dict[str, Any]],
    content_probe: ContentProbe,
) -> dict[str, Any]:
    if not isinstance(output, Image.Image):
        try:
            with Image.open(output) as opened:
                opened.load()
                return _verify_region(opened, region, detections, content_probe)
        except (OSError, ValueError):
            return _check(region, "failed", f"a_{region.method}_probe")
    finding = next(
        (
            detection
            for detection in detections
            if detection["id"] == region.finding_id
        ),
        None,
    )
    if finding is not None and finding["kind"] in {"text", "qr", "face"}:
        return _verify_finding(output, region, finding, content_probe)
    if region.method != "solid":
        return {
            "region_id": region.id,
            "status": "not_applicable",
            "method": f"{region.method}_region_structural_only",
        }

    uniform = _solid_interior(output, region.applied_bbox)
    return {
        "region_id": region.id,
        "status": "not_applicable" if uniform else "failed",
        "method": "solid_black_region_structural_only",
    }


def _verify_finding(
    output: Image.Image,
    region: AppliedRegion,
    finding: Mapping[str, Any],
    content_probe: ContentProbe,
) -> dict[str, Any]:
    kind = finding["kind"]
    try:
        evidence = content_probe(
            output,
            region.source_bbox,
            kinds=(kind,),
        )
    except Exception:
        return _check(region, "failed", f"a_{kind}_probe")

    unavailable = evidence.get("unavailable", ())
    if kind in unavailable:
        return _check(region, "not_applicable", f"a_{kind}_probe")

    try:
        if kind == "text":
            residual = int(evidence["residual_text"])
            status = "failed" if residual > 0 else "passed"
            return _check(region, status, "a_ocr_probe")

        if kind == "qr":
            detected = int(evidence["residual_qr_detected"])
            decodable = int(evidence["residual_qr_decodable"])
            if detected < 0 or decodable < 0:
                return _check(region, "failed", "a_qr_probe")
            if decodable > detected:
                return _check(region, "failed", "a_qr_probe")
            status = "failed" if detected > 0 or decodable > 0 else "passed"
            return _check(region, status, "a_qr_probe")

        residual = int(evidence["residual_face"])
        status = "failed" if residual > 0 else "passed"
        return _check(region, status, "a_face_probe")
    except (KeyError, TypeError, ValueError):
        return _check(region, "failed", f"a_{kind}_probe")


def _check(
    region: AppliedRegion,
    status: str,
    method: str,
) -> dict[str, str]:
    return {
        "region_id": region.id,
        "status": status,
        "method": method,
    }


def _default_content_probe(
    image: Any,
    bbox: tuple[int, int, int, int],
    *,
    kinds: tuple[str, ...],
) -> Mapping[str, Any]:
    from photocheck.detectors import probe_a_region

    return probe_a_region(image, bbox, kinds=kinds)


def _opaque_black(image: Image.Image, bbox: tuple[int, int, int, int]) -> bool:
    x, y, width, height = bbox
    expected = ((0, 0),) * 3 + (((255, 255),) if image.mode == "RGBA" else ())
    return all(image.crop(box).getextrema() == expected
               for box in tiles((x, y, x + width, y + height)))


def _percentile(counts: np.ndarray, q: float) -> float:
    """Linear percentile of the original 8-bit samples without expanding them."""
    cdf = counts.cumsum()
    rank = (int(cdf[-1]) - 1) * q
    lower = int(rank)
    a, b = np.searchsorted(cdf, [lower, min(lower + 1, cdf[-1] - 1)], side="right")
    return float(a + (b - a) * (rank - lower))


def _solid_interior(output: Image.Image, bbox: tuple[int, int, int, int]) -> bool:
    x, y, width, height = bbox
    if width <= 2 or height <= 2:
        return False
    counts = np.zeros((4, 256), dtype=np.int64)
    for box in tiles((x + 1, y + 1, x + width - 1, y + height - 1)):
        tile = output.crop(box)
        if tile.mode != "RGBA":
            tile = tile.convert("RGBA")
        counts += np.asarray(tile.histogram()).reshape(4, 256)
    rgb = counts[:3].sum(axis=0)
    return bool(
        rgb @ np.arange(256) <= 8 * rgb.sum()
        and _percentile(rgb, 0.99) <= 24
        and _percentile(counts[3], 0.01) >= 250
    )
