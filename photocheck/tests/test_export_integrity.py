"""Synthetic inputs only. Exercise the real encoder and the on-disk verifier."""
from __future__ import annotations

import struct
import zlib
from unittest.mock import patch

import pytest
from PIL import Image, JpegImagePlugin

from photocheck.contract import build_redaction_plan
from photocheck.core import ExportError, VerificationError, ingest_image, process_and_export, sanitize_image
from photocheck.core import export, redaction
from photocheck.tests.test_content_verification import finding


def chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data)))


@pytest.mark.parametrize("depth,kind", [(1, 0), (2, 0), (4, 0), (16, 0), (16, 2)])
def test_png_color_key_uses_original_sample_precision(tmp_path, depth, kind):
    # For 16-bit samples, the two pixels differ only in their low byte.
    header = struct.pack(">IIBBBBB", 2, 1, depth, kind, 0, 0, 0)
    key = b"\x23\x55" * (kind + 1) if depth == 16 else b"\x00\x01"
    row = key + b"\x23\x56" * (kind + 1) if depth == 16 else bytes([1 << (8 - depth)])
    source = tmp_path / "key.png"
    source.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"tRNS", key)
                       + chunk(b"IDAT", zlib.compress(b"\0" + row)) + chunk(b"IEND", b""))
    with ingest_image(source) as loaded:
        assert loaded.image.getpixel((0, 0)) == (255, 255, 255, 0)
        level = 35 if depth == 16 else 0
        assert loaded.image.getpixel((1, 0)) == (level, level, level, 255)


@pytest.mark.parametrize("mode", ["RGBA", "LA", "P", "RGB", "L", "1"])
def test_transparency_survives_canonical_load_and_export_without_hidden_color(tmp_path, mode):
    source = tmp_path / "input.png"
    image = Image.new(mode, (19, 11))
    if mode == "P":
        image.putpalette([13, 75, 98, 10, 20, 30])
        image.info["transparency"] = bytes([0, 128])
        image.putpixel((1, 0), 1)
    elif mode in {"RGBA", "LA"}:
        image.putpixel((0, 0), (45, 0) if mode == "LA" else (10, 20, 30, 0))
        image.putpixel((1, 0), (89, 128) if mode == "LA" else (40, 50, 60, 128))
    else:
        image.info["transparency"] = (0, 0, 0) if mode == "RGB" else 0
        image.putpixel((1, 0), (40, 50, 60) if mode == "RGB" else 255)
    image.save(source)
    original = source.read_bytes()
    expected = image.convert("RGBA").getpixel((1, 0))
    with ingest_image(source) as loaded:
        assert loaded.image.mode == "RGBA"
        assert loaded.image.getpixel((0, 0)) == (255, 255, 255, 0)
        assert loaded.image.getpixel((1, 0)) == expected
    with Image.open(source) as opened:
        result = sanitize_image(opened, tmp_path / "out", source_format="PNG")
    with Image.open(result.output_path) as saved:
        assert saved.getpixel((0, 0)) == (255, 255, 255, 0)
        assert saved.getpixel((1, 0)) == expected
    assert source.read_bytes() == original


def test_direct_jpeg_reconstruction_does_not_expose_hidden_colors(tmp_path):
    image = Image.new("RGBA", (60, 40), (35, 89, 128, 0))
    result = sanitize_image(image, tmp_path, source_format="JPEG")
    with Image.open(result.output_path) as output:
        assert output.getpixel((0, 0)) == (255, 255, 255)
    assert image.getpixel((0, 0)) == (35, 89, 128, 0)


@pytest.mark.parametrize("fmt", ["JPEG", "PNG"])
@pytest.mark.parametrize("damage", ["tail", "second_image", "truncated"])
def test_encoder_output_must_contain_exactly_one_complete_image(tmp_path, fmt, damage):
    image = Image.new("RGB", (90, 65), "white")
    payload = export._encode_sanitized_image(image, fmt)
    bad = {"tail": payload + b"extra", "second_image": payload * 2, "truncated": payload[:-2]}
    with patch.object(export, "_encode_sanitized_image", return_value=bad[damage]):
        with pytest.raises(ExportError):
            sanitize_image(image, tmp_path, source_format=fmt)
    assert not list(tmp_path.iterdir())


def test_file_identity_comes_from_the_encoder_before_writing(tmp_path):
    write = export._write_unique

    def substitute(directory, encoded, fmt):
        other = export._encode_sanitized_image(Image.new("RGB", (90, 65), "black"), fmt)
        return write(directory, other, fmt)

    with patch.object(export, "_write_unique", side_effect=substitute), pytest.raises(ExportError):
        sanitize_image(Image.new("RGB", (90, 65), "white"), tmp_path, source_format="JPEG")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("fault", ["crc", "profile", "unknown"])
def test_png_structure_checked_even_when_metadata_reader_would_pass(tmp_path, fault):
    image = Image.new("RGB", (30, 20), "white")
    payload = export._encode_sanitized_image(image, "PNG")
    if fault == "crc":
        bad = payload[:-1] + bytes([payload[-1] ^ 1])
    elif fault == "profile":
        start = payload.index(b"iCCP") - 4
        end = start + 12 + int.from_bytes(payload[start:start + 4], "big")
        bad = payload[:start] + chunk(b"iCCP", b"extra" + payload[start + 8:end - 4]) + payload[end:]
    else:
        bad = payload[:-12] + chunk(b"teSt", b"extra") + payload[-12:]
    with (patch.object(export, "read_metadata", return_value={}),
          patch.object(export, "_encode_sanitized_image", return_value=bad),
          pytest.raises(ExportError)):
        sanitize_image(image, tmp_path, source_format="PNG")
    assert not list(tmp_path.iterdir())


def test_small_solid_jpeg_avoids_chroma_bleed_without_changing_plain_exports(tmp_path):
    source = tmp_path / "source.jpg"
    Image.new("RGB", (120, 100), "red").save(source)
    with ingest_image(source) as loaded:
        for boxes in ([], [dict(id="manual-1", bbox=[9, 16, 3, 3], method="solid")]):
            plan = build_redaction_plan(loaded.descriptor, [], [], revision=1, manual_regions=boxes)
            result = process_and_export(loaded, plan, output_dir=tmp_path / "out", run_full_recheck=False)
            with Image.open(result.export.output_path) as saved:
                assert JpegImagePlugin.get_sampling(saved) == (0 if boxes else 2)
            assert result.verification["disposal_state"] == ("pending" if boxes else "not_applicable")


@pytest.mark.parametrize("kind", ["manual", "qr", "face", "text"])
@pytest.mark.parametrize("defect", ["alpha", "edge", "jpeg"])
def test_one_missing_solid_pixel_cannot_be_excused_by_a_clean_probe(tmp_path, kind, defect):
    source = tmp_path / ("in.jpg" if defect == "jpeg" else "in.png")
    Image.new("RGB" if defect == "jpeg" else "RGBA", (200, 120), "white").save(source)
    apply = redaction._apply_region

    def miss_one(image, box, method):
        apply(image, box, method)
        x, y, w, h = box
        if defect == "edge":
            image.putpixel((x + w - 1, y + h - 1), (1, 0, 0, 255))
        else:
            image.putpixel((90, 50), (0, 0, 0, 0) if defect == "alpha" else (255, 255, 255))

    def clear(*args, **kwargs):
        return dict(residual_face=0, residual_text=0, residual_qr_detected=0, residual_qr_decodable=0)

    with ingest_image(source) as loaded:
        descriptor = loaded.descriptor
        detections, decisions, manual = [], [], []
        if kind == "manual":
            manual.append(dict(id="manual-1", bbox=[70, 35, 60, 45], method="solid"))
        else:
            detection = finding(descriptor["image_id"], kind)
            detections.append(detection)
            decisions.append(dict(contract_version="photocheck/v4", record_type="Decision",
                                  finding_id=detection["id"], action="redact", revision=1))
        plan = build_redaction_plan(descriptor, detections, decisions, revision=1, manual_regions=manual)
        with patch.object(redaction, "_apply_region", side_effect=miss_one):
            with pytest.raises(VerificationError, match="solid"):
                process_and_export(loaded, plan, output_dir=tmp_path / "out", detections=detections,
                                   decisions=decisions, content_probe=clear, run_full_recheck=False)
    assert not list((tmp_path / "out").iterdir())
