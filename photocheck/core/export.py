"""K-02 metadata removal through pixel reconstruction."""

from __future__ import annotations

import hashlib
import io
import os
import re
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageCms, ImageStat, PngImagePlugin

from ._pixels import clean_copy, clear_hidden_colors, normalized_mode, tiles
from .ingest import IngestedImage
from .metadata import MetadataScanError, metadata_residual_tags, read_metadata

SUPPORTED_OUTPUT_FORMATS = frozenset({"JPEG", "PNG"})
_SRGB_ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
_PNG_PROFILE = b"ICC Profile\x00\x00" + zlib.compress(_SRGB_ICC)
_JPEG_HEADERS = {
    0xE0: b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00",
    0xE2: b"ICC_PROFILE\x00\x01\x01" + _SRGB_ICC,
}
_SCAN_MARKER = re.compile(rb"\xff[^\x00]")


class ExportError(ValueError):
    """Raised when a safe sanitized copy cannot be created."""


class UnsafeExportError(ExportError):
    """Raised when independent post-export verification finds metadata."""

    def __init__(self, residual_tags: tuple[str, ...]) -> None:
        self.residual_tags = residual_tags
        # PNG text keywords, like their values, can contain private input.
        super().__init__("sanitized export still contains metadata")


@dataclass(frozen=True)
class SanitizedExport:
    output_path: Path
    source_format: str
    output_sha256: str
    source_sha256: str | None
    pixel_mean_abs_diff: float
    has_transparency: bool = False


def sanitize_ingested(
    ingested: IngestedImage,
    output_dir: str | os.PathLike[str],
    *,
    exiftool_path: str | os.PathLike[str] | None = None,
) -> SanitizedExport:
    """Export normalized pixels using the encoding selected for the source format."""

    return sanitize_image(
        ingested.image,
        output_dir,
        source_format=ingested.source_format,
        source_sha256=ingested.source_sha256,
        exiftool_path=exiftool_path,
    )


def sanitize_image(
    image: Image.Image,
    output_dir: str | os.PathLike[str],
    *,
    source_format: str,
    source_sha256: str | None = None,
    has_solid_regions: bool = False,
    exiftool_path: str | os.PathLike[str] | None = None,
) -> SanitizedExport:
    """Reconstruct pixels, export without copied metadata, then verify the file."""

    source_format = source_format.upper()
    # Only the encoder changes. Reports must still identify the original format.
    output_format = "PNG" if source_format in {"WEBP", "BMP"} else source_format
    if output_format not in SUPPORTED_OUTPUT_FORMATS:
        raise ExportError("source format must be JPEG, PNG, WebP or BMP")
    if getattr(image, "n_frames", 1) != 1:
        raise ExportError("animated images are not supported")
    if image.width <= 0 or image.height <= 0:
        raise ExportError("image has invalid dimensions")

    working = _working_copy(image, output_format)
    output_path = None
    try:
        has_transparency = clear_hidden_colors(working)
        encoded = _encode_sanitized_image(working, output_format, has_solid_regions=has_solid_regions)
        if output_format == "PNG":
            _check_png(encoded)
        else:
            _check_jpeg(encoded)
        sha256 = hashlib.sha256(encoded).hexdigest()
        output_path = _write_unique(output_dir, encoded, output_format)
        del encoded
        if _sha256_file(output_path) != sha256:
            raise ExportError("written file differs from encoded image")
        pixel_mean_abs_diff = _verify_pixels(working, output_path, output_format)
        try:
            metadata = read_metadata(output_path, exiftool_path=exiftool_path, expected_sha256=sha256)
            residual_tags = metadata_residual_tags(metadata)
        except MetadataScanError:
            # K-02 permits the structural checks above as a fallback. K-09
            # still requires its own successful ExifTool read before delivery.
            if _sha256_file(output_path) != sha256:
                raise ExportError("image changed during export verification") from None
            residual_tags = ()
        if residual_tags:
            raise UnsafeExportError(residual_tags)
    except Exception:
        if output_path is not None:
            output_path.unlink(missing_ok=True)
        raise
    finally:
        working.close()

    return SanitizedExport(
        output_path=output_path,
        source_format=source_format,
        output_sha256=sha256,
        source_sha256=source_sha256,
        pixel_mean_abs_diff=pixel_mean_abs_diff,
        has_transparency=has_transparency,
    )


def _working_copy(image: Image.Image, output_format: str) -> Image.Image:
    try:
        image.load()
    except (OSError, ValueError) as exc:
        raise ExportError("image pixels are unavailable") from exc

    if output_format == "JPEG" and image.has_transparency_data:
        # A direct caller may supply transparency even though JPEG has no alpha.
        with image.convert("RGBA") as rgba:
            background = Image.new("RGB", image.size, "white")
            background.paste(rgba, mask=rgba.getchannel("A"))
            return background
    return clean_copy(image, normalized_mode(image))


def _encode_sanitized_image(
    image: Image.Image, output_format: str, *, has_solid_regions: bool = False,
) -> bytes:
    buffer = io.BytesIO()
    try:
        if output_format == "JPEG":
            image.save(
                buffer,
                format="JPEG",
                quality=92,
                # Chroma subsampling bleeds saturated colours into small black masks.
                subsampling=0 if has_solid_regions else -1,
                exif=b"",
                icc_profile=_SRGB_ICC,
            )
        else:
            image.save(
                buffer,
                format="PNG",
                pnginfo=PngImagePlugin.PngInfo(),
                icc_profile=_SRGB_ICC,
            )
    except (OSError, ValueError) as exc:
        raise ExportError("failed to encode sanitized image") from exc
    return buffer.getvalue()


def _write_unique(
    output_dir: str | os.PathLike[str],
    encoded: bytes,
    output_format: str,
) -> Path:
    directory = Path(output_dir)
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ExportError("cannot create output directory") from exc
    if not directory.is_dir():
        raise ExportError("output path is not a directory")

    extension = "jpg" if output_format == "JPEG" else "png"
    for _ in range(5):
        destination = directory / f"photocheck-{uuid.uuid4().hex}.{extension}"
        try:
            handle = destination.open("xb")
        except FileExistsError:
            continue
        except OSError as exc:
            raise ExportError("cannot create sanitized image") from exc
        try:
            with handle as stream:
                stream.write(encoded)
            return destination
        except OSError as exc:
            destination.unlink(missing_ok=True)
            raise ExportError("cannot write sanitized image") from exc
    raise ExportError("could not allocate a unique output filename")


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _verify_pixels(
    expected: Image.Image,
    output_path: Path,
    output_format: str,
) -> float:
    try:
        with Image.open(output_path) as decoded:
            decoded.load()
            if decoded.format != output_format:
                raise ExportError("sanitized image format does not match its extension")
            if decoded.size != expected.size:
                raise ExportError("sanitized image dimensions changed")
            if decoded.mode != expected.mode or getattr(decoded, "n_frames", 1) != 1:
                raise ExportError("sanitized image channels or frame count changed")
            if decoded.info.get("icc_profile") not in (None, _SRGB_ICC):
                raise UnsafeExportError(("unexpected_profile",))
            # Combine counts, not tile means. Edge tiles may have fewer pixels.
            bands = len(expected.getbands())
            histogram = [0] * (256 * bands)
            for box in tiles((0, 0, *expected.size)):
                actual = decoded.crop(box)
                difference = ImageChops.difference(expected.crop(box), actual)
                for i, count in enumerate(difference.histogram()):
                    histogram[i] += count
            mean = sum(ImageStat.Stat(histogram).mean) / bands
            if output_format == "PNG" and mean != 0:
                raise ExportError("lossless PNG export changed pixel values")
            return float(mean)
    except ExportError:
        raise
    except (OSError, ValueError) as exc:
        raise ExportError("sanitized image could not be reopened") from exc


def _check_png(payload: bytes) -> None:
    """Validate the limited chunk sequence produced by this RGB/RGBA encoder."""
    if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ExportError("unexpected PNG format")
    offset = 8
    previous = None
    view = memoryview(payload)
    while offset + 12 <= len(payload):
        length = int.from_bytes(payload[offset:offset + 4], "big")
        kind = payload[offset + 4:offset + 8]
        end = offset + 8 + length
        if end + 4 > len(payload) or zlib.crc32(view[offset + 4:end]) != int.from_bytes(
            payload[end:end + 4], "big"
        ):
            raise ExportError("invalid PNG chunk")
        if kind == b"IEND":
            if not length and previous == b"IDAT" and end + 4 == len(payload):
                return
            raise ExportError("unexpected PNG ending")
        if kind not in {b"IHDR", b"iCCP", b"IDAT"}:
            raise UnsafeExportError(("PNG:unexpected_chunk",))
        if kind == b"iCCP" and view[offset + 8:end] != _PNG_PROFILE:
            raise UnsafeExportError(("PNG:unexpected_profile",))
        if not (
            (kind == b"IHDR" and previous is None and length == 13)
            or (kind == b"iCCP" and previous == b"IHDR")
            or (kind == b"IDAT" and previous in {b"IHDR", b"iCCP", b"IDAT"})
        ):
            raise ExportError("unexpected PNG chunk order")
        previous, offset = kind, end + 4
    raise ExportError("missing PNG ending")


def _check_jpeg(payload: bytes) -> None:
    """Only the application's single-scan JPEG encoder is accepted here."""
    if not payload.startswith(b"\xff\xd8"):
        raise ExportError("unexpected JPEG format")
    offset = 2
    seen = set()
    while offset + 4 <= len(payload) and payload[offset] == 0xFF:
        marker = payload[offset + 1]
        length = int.from_bytes(payload[offset + 2:offset + 4], "big")
        end = offset + 2 + length
        if length < 2 or end > len(payload):
            raise ExportError("invalid JPEG segment")
        if marker == 0xDA:
            # A literal FF in scan data is followed by 00. The first marker
            # must terminate this scan and the entire file, even for two JPEGs.
            stop = _SCAN_MARKER.search(payload, end)
            if stop and stop.group() == b"\xff\xd9" and stop.end() == len(payload):
                return
            raise ExportError("unexpected JPEG ending")
        if marker in _JPEG_HEADERS:
            if marker in seen or payload[offset + 4:end] != _JPEG_HEADERS[marker]:
                raise UnsafeExportError(("JPEG:unexpected_header",))
            seen.add(marker)
        elif marker not in {0xC0, 0xC4, 0xDB}:
            raise UnsafeExportError(("JPEG:unexpected_segment",))
        offset = end
    raise ExportError("missing JPEG scan")
