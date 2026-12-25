from __future__ import annotations

import hashlib
import struct
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from PIL import ExifTags, Image, PngImagePlugin

from photocheck.contract import build_redaction_plan
from photocheck.core import (
    ExportError,
    ImageIngestError,
    ingest_image,
    metadata_residual_tags,
    process_and_export,
    read_metadata,
    sanitize_ingested,
    sanitize_image,
)
from photocheck.core.export import UnsafeExportError, _SRGB_ICC
from photocheck.tests.test_k01 import make_exif_jpeg


def png_chunk_types(path: Path) -> list[str]:
    payload = path.read_bytes()
    offset = 8
    chunk_types: list[str] = []
    while offset < len(payload):
        length = struct.unpack(">I", payload[offset : offset + 4])[0]
        chunk_type = payload[offset + 4 : offset + 8].decode("ascii")
        chunk_types.append(chunk_type)
        offset += 12 + length
    return chunk_types


class SanitizeTests(unittest.TestCase):
    def test_jpeg_export_removes_metadata_without_modifying_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            source = directory / "原始照片.jpg"
            make_exif_jpeg(source, orientation=6)
            source_hash = hashlib.sha256(source.read_bytes()).hexdigest()

            with ingest_image(source) as ingested:
                result = sanitize_ingested(ingested, directory / "output")
                self.assertNotEqual(result.output_path, source)
                self.assertTrue(result.output_path.name.startswith("photocheck-"))
                self.assertNotIn("原始照片", result.output_path.name)
                self.assertEqual(result.source_sha256, source_hash)
                self.assertLess(result.pixel_mean_abs_diff, 12)

            self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), source_hash)
            metadata = read_metadata(result.output_path)
            self.assertEqual(metadata_residual_tags(metadata), ())
            self.assertFalse(
                any(
                    key.startswith(("ExifIFD:", "GPS:", "IFD0:", "IFD1:", "XMP:", "IPTC:"))
                    for key in metadata
                )
            )
            with Image.open(result.output_path) as output:
                self.assertEqual(output.size, (40, 80))
                self.assertEqual(output.format, "JPEG")
                self.assertEqual(output.info.get("icc_profile"), _SRGB_ICC)

    def test_png_text_chunks_are_removed_and_pixels_are_lossless(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            source = directory / "截图.png"
            png_info = PngImagePlugin.PngInfo()
            png_info.add_text("Author", "Sensitive Author")
            png_info.add_text("Comment", "Sensitive Comment")
            original = Image.new("RGBA", (19, 13), (10, 20, 30, 128))
            original.save(source, format="PNG", pnginfo=png_info)

            source_chunks = png_chunk_types(source)
            self.assertIn("tEXt", source_chunks)
            with ingest_image(source) as ingested:
                expected_pixels = ingested.image.tobytes()
                result = sanitize_ingested(ingested, directory / "output")
                self.assertEqual(result.pixel_mean_abs_diff, 0)

            self.assertFalse(
                {"tEXt", "zTXt", "iTXt", "eXIf"} & set(png_chunk_types(result.output_path))
            )
            with Image.open(result.output_path) as output:
                output.load()
                self.assertEqual(output.size, (19, 13))
                self.assertEqual(output.mode, "RGBA")
                self.assertEqual(output.tobytes(), expected_pixels)
                self.assertEqual(output.info.get("icc_profile"), _SRGB_ICC)

    def test_oriented_webp_becomes_lossless_png_without_source_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            source = directory / "mislabelled.jpg"
            exif = Image.Exif()
            exif[ExifTags.Base.Orientation] = 6
            exif[ExifTags.Base.Make] = "PhotoCheckTest"
            image = Image.new("RGBA", (80, 40), (22, 33, 44, 128))
            image.putpixel((0, 0), (210, 20, 30, 255))
            image.save(source, format="WEBP", lossless=True, exif=exif.tobytes())
            original = source.read_bytes()

            with ingest_image(source) as ingested:
                expected = ingested.image.tobytes()
                result = sanitize_ingested(ingested, directory / "output")

            self.assertEqual(result.source_format, "WEBP")
            self.assertEqual(result.output_path.suffix, ".png")
            self.assertEqual(result.pixel_mean_abs_diff, 0)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(metadata_residual_tags(read_metadata(result.output_path)), ())
            with Image.open(result.output_path) as output:
                self.assertEqual(output.format, "PNG")
                self.assertEqual(output.size, (40, 80))
                self.assertEqual(output.getpixel((39, 0)), (210, 20, 30, 255))
                self.assertEqual(output.tobytes(), expected)

    def test_bmp_pipeline_uses_png(self) -> None:
        self._check_png_pipeline("BMP", "RGB", (80, 110, 140))

    def test_webp_pipeline_preserves_alpha_outside_mask(self) -> None:
        self._check_png_pipeline("WEBP", "RGBA", (80, 110, 140, 128))

    def _check_png_pipeline(self, fmt: str, mode: str, color: tuple[int, ...]) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            source = directory / f"photo.{fmt.lower()}"
            Image.new(mode, (80, 60), color).save(source, format=fmt, lossless=True)
            original = source.read_bytes()
            box = {"id": "manual-001", "bbox": [20, 15, 40, 30], "method": "solid"}
            with ingest_image(source) as ingested:
                for regions, state in (([], "not_applicable"), ([box], "pending")):
                    plan = build_redaction_plan(
                        ingested.descriptor, [], [], revision=1, manual_regions=regions
                    )
                    result = process_and_export(
                        ingested, plan, output_dir=directory / "out", run_full_recheck=False
                    )
                    export = result.export
                    self.assertEqual(result.verification["disposal_state"], state)
                    self.assertEqual(export.source_format, fmt)
                    self.assertEqual(export.output_path.suffix, ".png")
                    self.assertEqual(export.source_sha256, hashlib.sha256(original).hexdigest())
                    digest = hashlib.sha256(export.output_path.read_bytes()).hexdigest()
                    self.assertEqual(export.output_sha256, digest)
                    with Image.open(export.output_path) as output:
                        self.assertEqual(output.format, "PNG")
                        self.assertEqual(output.size, (80, 60))
                        self.assertEqual(output.getpixel((0, 0)), color)
                        if regions:
                            center = output.convert("RGBA").getpixel((40, 30))
                            self.assertEqual(center, (0, 0, 0, 255))
                        else:
                            self.assertEqual(output.tobytes(), ingested.image.tobytes())
            self.assertEqual(source.read_bytes(), original)

    def test_animated_webp_is_rejected_before_export(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "animated.webp"
            first = Image.new("RGB", (16, 16), "red")
            second = Image.new("RGB", first.size, "blue")
            first.save(source, format="WEBP", save_all=True, append_images=[second], duration=100)
            with self.assertRaises(ImageIngestError):
                ingest_image(source)
            with Image.open(source) as animated, self.assertRaises(ExportError):
                sanitize_image(animated, temp_dir, source_format="WEBP")

    def test_wrong_encoder_format_is_rejected_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source = Path(temp_dir) / "photo.bmp"
            image = Image.new("RGB", (8, 6))
            image.save(source)
            with mock.patch(
                "photocheck.core.export._encode_sanitized_image", return_value=source.read_bytes()
            ), self.assertRaisesRegex(ExportError, "format"):
                sanitize_image(image, temp_dir, source_format="BMP")
            self.assertEqual(list(Path(temp_dir).iterdir()), [source])

    def test_failed_write_removes_only_the_new_partial_output(self) -> None:
        @contextmanager
        def fail_on_close(path, mode):
            with open(path, mode) as stream:
                yield stream
                raise OSError("disk full")

        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            existing = directory / "keep.png"
            existing.write_bytes(b"unchanged")
            with mock.patch.object(Path, "open", fail_on_close), self.assertRaises(ExportError):
                sanitize_image(Image.new("RGB", (8, 6)), directory, source_format="PNG")
            self.assertEqual(list(directory.iterdir()), [existing])
            self.assertEqual(existing.read_bytes(), b"unchanged")

    def test_each_export_gets_a_unique_safe_filename(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            image = Image.new("RGB", (8, 6), (90, 100, 110))
            first = sanitize_image(image, directory, source_format="PNG")
            second = sanitize_image(image, directory, source_format="PNG")
            self.assertNotEqual(first.output_path, second.output_path)
            self.assertTrue(first.output_path.is_file())
            self.assertTrue(second.output_path.is_file())

    def test_unsupported_source_format_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image = Image.new("RGB", (2, 2))
            with self.assertRaises(ExportError):
                sanitize_image(image, temp_dir, source_format="GIF")

    def test_exiftool_failure_uses_structural_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            image = Image.new("RGB", (8, 6), (90, 100, 110))
            result = sanitize_image(
                image,
                directory,
                source_format="PNG",
                exiftool_path=directory / "missing-exiftool.exe",
            )
            self.assertTrue(result.output_path.is_file())
            self.assertFalse(
                {"tEXt", "zTXt", "iTXt", "eXIf"} & set(png_chunk_types(result.output_path))
            )

    def test_fallback_rejects_text_chunks_if_encoder_regresses(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            directory = Path(temp_dir)
            image = Image.new("RGB", (8, 6), (90, 100, 110))
            dirty = Image.new("RGB", (8, 6), (90, 100, 110))
            info = PngImagePlugin.PngInfo()
            info.add_text("Comment", "sensitive")
            buffer = Path(directory / "dirty.png")
            dirty.save(buffer, format="PNG", pnginfo=info)

            with mock.patch(
                "photocheck.core.export._encode_sanitized_image",
                return_value=buffer.read_bytes(),
            ):
                with self.assertRaises(UnsafeExportError):
                    sanitize_image(
                        image,
                        directory / "output",
                        source_format="PNG",
                        exiftool_path=directory / "missing-exiftool.exe",
                    )


if __name__ == "__main__":
    unittest.main()
