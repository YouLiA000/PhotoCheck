"""Real ExifTool fixtures, generated per test. No raw metadata in public evidence."""

from __future__ import annotations

import hashlib
import json
import subprocess
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import piexif
import pytest
from PIL import Image, PngImagePlugin

from app import metadata_review, server, service
from photocheck.core import MetadataScanError, UnsafeExportError, VerificationError, metadata_residual_tags
from photocheck.core import metadata as core_metadata

MARKER = "fixture-private-value"
KEYWORD = "fixture-private-key"


def make_image(path, kind):
    image = Image.new("RGB", (240, 160), "white")
    if kind == "gps":
        thumb = BytesIO()
        image.resize((60, 40)).save(thumb, "JPEG")
        fields = {
            "0th": {piexif.ImageIFD.Artist: MARKER.encode()},
            "Exif": {piexif.ExifIFD.BodySerialNumber: MARKER.encode()},
            "GPS": {piexif.GPSIFD.GPSLatitudeRef: b"N",
                    piexif.GPSIFD.GPSLatitude: ((1, 1), (2, 1), (3, 1))},
            "1st": {}, "thumbnail": thumb.getvalue(),
        }
        image.save(path, exif=piexif.dump(fields), comment=MARKER.encode())
    elif kind == "png":
        info = PngImagePlugin.PngInfo()
        info.add_text(KEYWORD, MARKER)
        info.add_itxt("Description", MARKER)
        image.save(path, pnginfo=info)
    elif kind == "annotations":
        image.save(path)
        # Write only a fresh synthetic JPEG in the test's private directory.
        subprocess.run([str(service._EXIFTOOL), "-overwrite_original",
                        "-XMP-iptcExt:PersonInImage=" + MARKER, "-IPTC:By-line=" + MARKER,
                        str(path)], capture_output=True, timeout=20, check=True)
    else:
        image.save(path)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / name
        folder.mkdir()
        monkeypatch.setattr(service, name, folder)
    core_metadata.clear_metadata_cache()
    return tmp_path


@pytest.mark.parametrize("kind,ext,expected", [
    ("gps", "jpg", {"gps", "serial", "thumbnail", "author", "comment"}),
    ("annotations", "jpg", {"xmp_person", "iptc"}),
    ("png", "png", {"png"}),
    ("plain", "jpg", set()), ("plain", "png", set()),
    ("plain", "webp", set()), ("plain", "bmp", set()),
])
def test_real_source_to_export_comparison(isolated, kind, ext, expected):
    original = isolated / ("private-original." + ext)
    make_image(original, kind)
    raw = original.read_bytes()
    found = service.detect_upload(raw)
    source = found["source_metadata"]
    categories = {r["id"] for r in source}
    assert expected <= categories
    if not expected:
        assert not categories
    assert all(set(row) == {"id", "label", "risk"} for row in source)
    assert not any(d["bbox"] for d in found["detections"])
    key = found["analysis_id"]
    report = service.process(found["source_id"], [], analysis_id=key)
    assert report["decisions"] == {"redact": 0, "retain": 0}
    assert report["disposal_state"] == "not_applicable"
    assert report["delivery"]["mode"] == "ready"
    saved = json.loads(service.report_file("json", key).read_text(encoding="utf-8"))
    text = service.report_file("txt", key).read_text(encoding="utf-8")
    assert report["metadata"] == saved["metadata"] == {
        "status": "verified", "source": source, "output": [],
    }
    assert all(row["label"] in text for row in source)
    assert ("原图检出 → 副本未检出" in text) == bool(source)
    assert "副本经 ExifTool 回读" in text
    assert not core_metadata._METADATA_CACHE
    file = service.output_image(key)
    digest = hashlib.sha256(file.read_bytes()).hexdigest()
    assert digest == saved["export"]["sha256"]
    independent = core_metadata.read_metadata(file, exiftool_path=service._EXIFTOOL, expected_sha256=digest)
    assert metadata_residual_tags(independent) == ()
    published = json.dumps([found, saved, report], ensure_ascii=False) + text
    for value in (MARKER, KEYWORD, "private-original"):
        assert value not in published and value.encode() not in file.read_bytes()
    assert service.cleanup_analysis(key)["cleared"]
    assert original.read_bytes() == raw
    assert not any(service.OUTPUTS.iterdir()) and not any(service.UPLOADS.iterdir())


def test_category_projection_drops_private_keys_values_and_unrecognised_types():
    source = SimpleNamespace(
        detections=[{"kind": "meta", "subtype": MARKER}],
        get_raw_metadata=lambda: {
            "XMP-mwg-rs:RegionName": MARKER, "C2PA:Claim": MARKER,
            "PNG:" + KEYWORD: MARKER, "File:FileName": MARKER, "ICC_Profile:Copyright": MARKER,
            "PNG:BitDepth": 8, "Composite:ImageSize": MARKER,
        },
    )
    tags = metadata_review.categories(source)
    assert set(tags) == {"xmp_person", "credentials", "png"}
    safe = json.dumps(metadata_review.comparison(tags, True))
    assert KEYWORD not in safe and MARKER not in safe


def test_metadata_errors_never_publish_tags_or_diagnostics():
    cause = MetadataScanError(MARKER)
    failed = VerificationError(MARKER)
    failed.__cause__ = cause
    assert KEYWORD not in str(UnsafeExportError((KEYWORD,)))
    for error in (cause, failed, UnsafeExportError((KEYWORD,))):
        message = server._public_error(error)
        assert "元数据" in message
        assert not any(s in message for s in (KEYWORD, MARKER))


def test_warning_during_upload_explains_retry_without_echoing_the_diagnostic(isolated):
    sample = isolated / "upload.png"
    make_image(sample, "png")
    payload = [{"File:FileType": "PNG", "ExifTool:Warning": MARKER}]
    result = SimpleNamespace(returncode=0, stdout=json.dumps(payload).encode())
    with patch.object(core_metadata.subprocess, "run", return_value=result):
        with pytest.raises(ValueError) as caught:
            service.detect_upload(sample.read_bytes())
    message = server._public_error(caught.value)
    assert "原图" in message and "ExifTool" in message and "告警" in message
    assert MARKER not in message and MARKER not in str(caught.value)
    assert not any(service.UPLOADS.iterdir()) and not service.SESSION.analyses


@pytest.mark.parametrize("broken", ["residual", "scan", "warning"])
def test_final_verifier_failure_withdraws_output_even_after_successful_encoding(isolated, broken):
    original = isolated / "test.png"
    make_image(original, "png")
    found = service.detect_upload(original.read_bytes())
    key = found["analysis_id"]
    with patch("photocheck.core.verification.read_metadata") as scan:
        if broken == "warning":
            scan.side_effect = core_metadata.ExifToolWarningError(MARKER)
        elif broken == "scan":
            scan.side_effect = MetadataScanError(MARKER)
        else:
            scan.return_value = {"PNG:" + KEYWORD: MARKER}
        with pytest.raises(VerificationError) as caught:
            service.process(found["source_id"], [], analysis_id=key)
    message = server._public_error(caught.value)
    assert "副本元数据核验未完成" in message and MARKER not in message
    assert ("告警" in message) == (broken == "warning")
    assert scan.call_args.kwargs["expected_sha256"]
    assert key not in service.SESSION.published
    assert not any(service.OUTPUTS.iterdir())
    assert service.cleanup_analysis(key)["cleared"]
