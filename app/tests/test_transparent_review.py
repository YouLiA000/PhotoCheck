"""Check alpha-only QR patterns through detection, review and the downloadable ZIP."""
from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import qrcode
from PIL import Image

from app import service
from photocheck.detectors import probe_a_region


@pytest.fixture
def local_session(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for name in ("UPLOADS", "OUTPUTS"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setattr(service, name, directory)
    return service.SESSION


def png(image):
    data = BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


@pytest.mark.parametrize("background", [0, 24])
def test_qr_visible_only_through_alpha_is_detected_and_verified(local_session, background):
    qr = qrcode.make("https://example.org/alpha", version=2, box_size=8, border=4).convert("L")
    image = Image.new("RGB", qr.size, "black")
    image.putalpha(qr.point(lambda value: background if value else 255))
    raw = png(image)
    found = service.detect_upload(raw)
    key = found["analysis_id"]
    codes = [d for d in found["detections"] if d["kind"] == "qr"]
    assert len(codes) == 1 and found["has_transparency"] is True
    source = service.resolve_source(found["source_id"])
    code = codes[0]
    assert probe_a_region(image, tuple(code["bbox"]), kinds=("qr",))["residual_qr_detected"] == 1
    status, boxes = service._find_uncovered_qr_like(source, {"items": []})
    assert status == "completed" and len(boxes) == 1

    kept = service.process(found["source_id"], [], analysis_id=key)
    assert kept["full_recheck"]["retained_count"] == 1
    assert kept["delivery"]["mode"] == "confirm"
    assert not kept["undecoded_qr"]
    result = service.process(found["source_id"], [code["id"]], method="blur", analysis_id=key)
    assert result["region_state"] == "passed"
    assert result["plan_regions"][0]["method"] == "solid"
    assert not result["full_recheck"]["detections"] and not result["undecoded_qr"]
    assert result["delivery"]["mode"] == "confirm"
    assert result["export"]["has_transparency"] is True
    assert any("透明" in reason for reason in result["delivery"]["reasons"])
    assert "透明" in service.report_file("txt", key).read_text(encoding="utf-8")
    saved = json.loads(service.report_file("json", key).read_text(encoding="utf-8"))
    assert saved["export"] == result["export"]
    request = dict(analysis_id=key, export_id=result["export_id"],
                   revision=result["plan_revision"], sha256=result["export"]["sha256"])
    with pytest.raises(ValueError, match="确认"):
        local_session.read_export(request, "download")
    with pytest.raises(service.BatchItemError):
        service.write_batch_zip([request], BytesIO())
    _, preview = local_session.read_export(request, "preview")
    with Image.open(BytesIO(preview)) as reviewed:
        assert reviewed.mode == "RGBA" and reviewed.getpixel((0, 0))[3] == background
    request["confirmed"] = True
    _, copy = local_session.read_export(request, "download")
    archive = BytesIO()
    service.write_batch_zip([request], archive)
    with ZipFile(archive) as bundle:
        assert bundle.read("photo-01.png") == copy == Path(result["output_path"]).read_bytes()
    with Image.open(BytesIO(copy)) as output:
        assert output.getpixel((0, 0))[3] == background
        assert output.getpixel((130, 130)) == (0, 0, 0, 255)
    assert source.read_bytes() == raw
    assert service.cleanup_analysis(key)["cleared"]


def test_fully_opaque_alpha_channel_does_not_require_confirmation(local_session):
    found = service.detect_upload(png(Image.new("RGBA", (160, 120), "white")))
    key = found["analysis_id"]
    assert found["has_transparency"] is False
    result = service.process(found["source_id"], [], analysis_id=key)
    assert result["export"]["has_transparency"] is False
    assert result["delivery"]["mode"] == "ready"
    assert service.cleanup_analysis(key)["cleared"]


def test_initially_missed_translucent_code_blocks_export_even_with_confirmation(local_session):
    qr = qrcode.make("https://example.org/alpha", version=2, box_size=8, border=4).convert("L")
    image = Image.new("RGB", qr.size, "black")
    image.putalpha(qr.point(lambda value: 24 if value else 255))
    # Only suppress the initial finding. Both output probes run against the real file.
    empty = SimpleNamespace(detections=[], timings_ms={}, warnings=[])
    with patch.object(service, "analyze_a", return_value=empty):
        found = service.detect_upload(png(image))
    key = found["analysis_id"]
    result = service.process(found["source_id"], [], analysis_id=key)
    assert result["full_recheck"]["unplanned_count"] == 1
    assert len(result["undecoded_qr"]) == 1
    assert result["delivery"]["mode"] == "blocked" and result["output_url"] is None
    item = dict(analysis_id=key, export_id=result["export_id"], confirmed=True,
                revision=result["plan_revision"], sha256=result["export"]["sha256"])
    with pytest.raises(ValueError, match="无法交付"):
        local_session.read_export(item, "download")
    stream = BytesIO()
    with pytest.raises(service.BatchItemError):
        service.write_batch_zip([item], stream)
    assert stream.getvalue() == b""
    assert service.cleanup_analysis(key)["cleared"]
