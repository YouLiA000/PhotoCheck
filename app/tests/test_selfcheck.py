"""The packaged self-check must fail on incomplete or inconsistent evidence."""

from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from PIL import Image

from app import selfcheck


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck, "check_metadata", Mock())
    original = tmp_path / "sample.jpg"
    original.write_bytes(b"original")
    folder = tmp_path / "run-1"
    folder.mkdir()
    output = folder / "copy.png"
    Image.new("RGB", (4, 3)).save(output)
    items = [
        {"id": key, "kind": kind, "subtype": key}
        for key, kind in [("phone", "text"), ("qr_vcard", "qr"), ("qr_wifi", "qr"),
                          ("device", "meta")]
    ]
    selected = [d["id"] for d in items if d["kind"] != "meta"]
    regions = [{"id": f"r-{i}", "finding_id": i, "method": "solid"} for i in selected]
    report = {
        "disposal_state": "passed", "exiftool": True, "plan_revision": 1,
        "region_state": "passed", "delivery": {"mode": "ready", "reasons": []},
        "metadata": {"source": [], "status": "verified", "output": []},
        "decisions": {"redact": 3, "retain": 0}, "plan_items": 3, "plan_regions": regions,
        "checks": [{"region_id": r["id"], "status": "passed"} for r in regions],
        "warnings": [], "residuals": [], "undecoded_qr": [], "qr_probe_status": "completed",
        "full_recheck": {"image_id": "img", "retained_count": 0, "unplanned_count": 0,
                         "warnings": [], "detections": [], "unplanned": []},
        "export": {"source_sha256": selfcheck.digest(original), "sha256": selfcheck.digest(output),
                   "name": output.name},
    }
    (folder / "report.json").write_text(
        json.dumps({**report, "image": {"image_id": "img"}}), encoding="utf-8")
    (folder / "report.txt").write_text("sample report", encoding="utf-8")

    def cleanup(key):
        for path in folder.iterdir():
            path.unlink()
        folder.rmdir()
        return {"cleared": True}

    stub = Mock()
    stub.resolve_source.return_value = original
    stub.detect.return_value = {"analysis_id": "key", "image_id": "img", "warnings": [],
                                "width": 4, "height": 3, "detections": items, "source_metadata": []}
    stub.process.return_value = report
    stub.output_image.return_value = output
    stub.report_file.side_effect = lambda kind, key: folder / f"report.{kind}"
    stub.cleanup_analysis.side_effect = cleanup
    return stub


def test_sample_preserves_source_and_excludes_metadata(service):
    selfcheck.check_sample(service, "demo-02")
    assert service.resolve_source.return_value.read_bytes() == b"original"
    assert service.process.call_args.args[1] == ["phone", "qr_vcard", "qr_wifi"]
    assert not service.output_image.return_value.parent.exists()
    selfcheck.check_metadata.assert_called_once()


@pytest.mark.parametrize("change", [
    {"disposal_state": value} for value in ("pending", "failed", "not_applicable")
] + [{"checks": []}, {"residuals": [{}]}, {"undecoded_qr": [[0, 0, 1, 1]]},
     {"plan_revision": 2}, {"warnings": ["warning"]}, {"full_recheck": None},
     {"qr_probe_status": "skipped"}, {"exiftool": False}, {"region_state": "pending"},
     {"delivery": {"mode": "blocked", "reasons": []}}, {"metadata": None},
     {"metadata": {"source": [], "status": "verified", "output": None}}])
def test_incomplete_verification_fails_even_before_reading_reports(service, change):
    service.process.return_value.update(change)
    with pytest.raises(selfcheck.CheckFailure):
        selfcheck.check_sample(service, "demo-02")
    service.report_file.assert_not_called()
    service.cleanup_analysis.assert_called_once_with("key")


@pytest.mark.parametrize("field,value", [("unplanned_count", 1), ("warnings", ["warning"]),
                                         ("detections", [{}]), ("image_id", "other")])
def test_full_recheck_must_cover_this_sample(service, field, value):
    service.process.return_value["full_recheck"][field] = value
    with pytest.raises(selfcheck.CheckFailure, match="full-image"):
        selfcheck.check_sample(service, "demo-02")


def test_duplicate_region_cannot_hide_a_missing_check(service):
    checks = service.process.return_value["checks"]
    checks[1] = checks[0]
    with pytest.raises(selfcheck.CheckFailure, match="region checks"):
        selfcheck.check_sample(service, "demo-02")


def test_missing_detection_is_not_vacuous_success(service):
    service.detect.return_value["detections"] = []
    with pytest.raises(selfcheck.CheckFailure, match="findings"):
        selfcheck.check_sample(service, "demo-02")
    service.process.assert_not_called()
    service.cleanup_analysis.assert_called_once_with("key")


@pytest.mark.parametrize("kind", ["image", "json", "txt"])
def test_corrupt_or_stale_artifacts_fail_and_clean_up(service, kind):
    if kind == "image":
        service.output_image.return_value.write_bytes(b"changed")
    else:
        path = service.report_file(kind, "key")
        text = path.read_text(encoding="utf-8").replace("passed", "pending") if kind == "json" else ""
        path.write_text(text, encoding="utf-8")
    with pytest.raises(selfcheck.CheckFailure):
        selfcheck.check_sample(service, "demo-02")
    service.cleanup_analysis.assert_called_once_with("key")


def test_claimed_cleanup_must_remove_the_directory(service):
    service.cleanup_analysis.side_effect = None
    service.cleanup_analysis.return_value = {"cleared": True}
    with pytest.raises(selfcheck.CheckFailure, match="cleanup"):
        selfcheck.check_sample(service, "demo-02")


def test_partial_failure_does_not_touch_existing_work(tmp_path, monkeypatch):
    stub = Mock(OUTPUTS=tmp_path)
    sentinel = tmp_path / "existing"
    sentinel.touch()
    monkeypatch.setattr(selfcheck, "check_runtime", lambda service: None)

    def interrupt(service, name):
        (service.OUTPUTS / "partial").touch()
        raise PermissionError

    monkeypatch.setattr(selfcheck, "check_sample", interrupt)
    with pytest.raises(PermissionError):
        selfcheck.run(stub)
    assert stub.OUTPUTS == tmp_path
    assert list(tmp_path.iterdir()) == [sentinel]


def test_no_sensitive_diagnostics_on_read_only_fallback(tmp_path, capsys):
    stub = Mock(WORK=tmp_path)
    stub.status.return_value = {"detectors": {"ocr": "ok", "qr": "ok", "face": "ok",
                                              "qr_backend": "pyzbar"}}
    stub.exiftool_path.return_value = None
    with pytest.raises(selfcheck.CheckFailure, match="ExifTool missing"):
        selfcheck.check_runtime(stub)
    message = capsys.readouterr().out
    assert "system temp" in message and str(tmp_path) not in message


def test_work_probe_never_overwrites_existing_files(tmp_path, monkeypatch):
    from app import service as app_service

    monkeypatch.setattr(app_service, "APP_ROOT", tmp_path / "app")
    work = tmp_path / "work"
    work.mkdir()
    sentinel = work / ".write-probe"
    sentinel.write_bytes(b"keep")
    assert app_service._work_root() == work
    assert sentinel.read_bytes() == b"keep"
    assert not list(work.rglob(".probe-*"))


def test_unwritable_output_falls_back_without_modifying_it(tmp_path, monkeypatch):
    from app import service as app_service

    monkeypatch.setattr(app_service, "APP_ROOT", tmp_path / "app")
    monkeypatch.setattr(app_service.tempfile, "gettempdir", lambda: str(tmp_path / "temp"))
    blocked = tmp_path / "work/outputs"
    blocked.parent.mkdir()
    blocked.write_bytes(b"keep")
    assert app_service._work_root() == tmp_path / "temp/photocheck-work"
    assert blocked.read_bytes() == b"keep"
