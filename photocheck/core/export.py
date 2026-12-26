"""K-02 metadata removal through pixel reconstruction."""

from __future__ import annotations

import io
import os
import uuid
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageChops, ImageCms, ImageStat, PngImagePlugin

from ._pixels import clean_copy, tiles
from .ingest import IngestedImage
from .metadata import MetadataScanError, metadata_residual_tags, read_metadata

SUPPORTED_OUTPUT_FORMATS = frozenset({"JPEG", "PNG"})
_SRGB_ICC = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()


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
        encoded = _encode_sanitized_image(working, output_format)
        output_path = _write_unique(output_dir, encoded, output_format)
        del encoded
        sha256 = _sha256_file(output_path)
        pixel_mean_abs_diff = _verify_pixels(working, output_path, output_format)
        try:
            metadata = read_metadata(output_path, exiftool_path=exiftool_path, expected_sha256=sha256)
            residual_tags = metadata_residual_tags(metadata)
        except MetadataScanError:
            # K-02's documented fallback: when ExifTool is unavailable, rebuild
            # from a new canvas and inspect the encoded file with Pillow / the
            # container's own structure. This checks metadata channels without
            # sending the image anywhere.
            residual_tags = _pillow_meta_residual_tags(output_path, output_format)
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
    )


def _working_copy(image: Image.Image, output_format: str) -> Image.Image:
    try:
        image.load()
    except (OSError, ValueError) as exc:
        raise ExportError("image pixels are unavailable") from exc

    mode = "RGBA" if output_format == "PNG" and image.mode == "RGBA" else "RGB"
    return clean_copy(image, mode)


def _encode_sanitized_image(image: Image.Image, output_format: str) -> bytes:
    buffer = io.BytesIO()
    try:
        if output_format == "JPEG":
            image.save(
                buffer,
                format="JPEG",
                quality=92,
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
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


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
            # Combine counts, not tile means. Edge tiles may have fewer pixels.
            bands = len(expected.getbands())
            histogram = [0] * (256 * bands)
            for box in tiles((0, 0, *expected.size)):
                actual = decoded.crop(box)
                if actual.mode != expected.mode:
                    actual = actual.convert(expected.mode)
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


def _pillow_meta_residual_tags(path: Path, output_format: str) -> tuple[str, ...]:
    """Conservative metadata-channel scan used only without ExifTool."""

    try:
        with Image.open(path) as image:
            image.load()
            info_keys = {str(key).lower() for key in image.info}
    except (OSError, ValueError) as exc:
        raise ExportError("sanitized image could not be reopened") from exc

    residuals: set[str] = set()
    for key in info_keys:
        if key in {
            "exif",
            "xmp",
            "comment",
            "photoshop",
            "iptc",
            "adobe",
            "author",
            "description",
            "title",
        }:
            residuals.add(f"Pillow:{key}")

    payload = path.read_bytes()
    if output_format == "PNG":
        residuals.update(_png_metadata_chunks(payload))
    else:
        residuals.update(_jpeg_metadata_segments(payload))
    return tuple(sorted(residuals))


def _png_metadata_chunks(payload: bytes) -> set[str]:
    residuals: set[str] = set()
    offset = 8
    while offset + 12 <= len(payload):
        try:
            length = int.from_bytes(payload[offset : offset + 4], "big")
        except ValueError:
            break
        if length < 0 or offset + 12 + length > len(payload):
            residuals.add("PNG:invalid_chunk")
            break
        kind = payload[offset + 4 : offset + 8]
        if kind in {b"eXIf", b"tEXt", b"zTXt", b"iTXt"}:
            residuals.add(f"PNG:{kind.decode('ascii')}")
        offset += 12 + length
        if kind == b"IEND":
            break
    return residuals


def _jpeg_metadata_segments(payload: bytes) -> set[str]:
    """Reject image metadata segments while allowing JFIF and sRGB ICC."""

    residuals: set[str] = set()
    if not payload.startswith(b"\xff\xd8"):
        return {"JPEG:missing_soi"}
    offset = 2
    while offset + 4 <= len(payload):
        if payload[offset] != 0xFF:
            residuals.add("JPEG:invalid_segment")
            break
        while offset < len(payload) and payload[offset] == 0xFF:
            offset += 1
        if offset >= len(payload):
            break
        marker = payload[offset]
        offset += 1
        if marker in {0xDA, 0xD9}:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if offset + 2 > len(payload):
            residuals.add("JPEG:truncated_segment")
            break
        length = int.from_bytes(payload[offset : offset + 2], "big")
        if length < 2 or offset + length > len(payload):
            residuals.add("JPEG:invalid_segment")
            break
        body = payload[offset + 2 : offset + length]
        if marker == 0xE1:
            if body.startswith(b"Exif\x00\x00"):
                residuals.add("APP1:Exif")
            elif b"http://ns.adobe.com/xap" in body:
                residuals.add("APP1:XMP")
            else:
                residuals.add("APP1:unknown")
        elif marker == 0xE2 and not body.startswith(b"ICC_PROFILE\x00"):
            residuals.add("APP2:unknown")
        elif marker == 0xED:
            residuals.add("APP13:Photoshop")
        elif marker == 0xFE:
            residuals.add("COM")
        elif marker in range(0xE3, 0xF0):
            residuals.add(f"APP{marker - 0xE0}")
        offset += length
    return residuals
