"""End-to-end delivery gates on synthetic, local-only files."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import threading
import time
from contextlib import nullcontext
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from PIL import Image

from app import server, service


@pytest.fixture
def records(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "SESSION", service.Session())
    for attr in ("UPLOADS", "OUTPUTS"):
        folder = tmp_path / attr
        folder.mkdir()
        monkeypatch.setattr(service, attr, folder)
    key = "a" * 32
    source = service.UPLOADS / (key + ".jpg")
    source.write_bytes(b"local-only")
    service.SESSION.add(service.Analysis(
        key, "upload:" + key, source, {"image_id": "img", "width": 32, "height": 32}, (), {}, (),
        metadata_categories=(),
    ))
    return key


@pytest.fixture
def client(records):
    httpd = server.serve(port=0)
    thread = threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True)
    thread.start()

    def request(route, data=None):
        conn = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=5)
        try:
            conn.request("POST" if data is not None else "GET", route,
                         body=json.dumps(data) if data is not None else None,
                         headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, response.read()
        finally:
            conn.close()

    try:
        yield request
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(3)


def test_old_style_links_cannot_read_the_latest_tab(client, records):
    path = service.OUTPUTS / "run-12345678" / "result.jpg"
    path.parent.mkdir()
    path.write_bytes(b"incomplete")
    service.SESSION.set_output(records, path)
    for route in ("/api/output-image", f"/api/output-image?analysis={records}&v=1",
                  f"/api/preview?analysis={records}", "/api/report?kind=json"):
        status, data = client(route)
        assert status >= 400 and b"incomplete" not in data


def test_old_run_folder_preserves_user_files(records):
    folder = service.OUTPUTS / "run-12345678"
    folder.mkdir()
    mine = folder / "personal-copy.jpg"
    mine.write_bytes(b"keep")
    old = time.time() - 48 * 3600
    os.utime(folder, (old, old))
    service.purge_stale_work()
    assert mine.read_bytes() == b"keep"


def test_cleanup_failure_revokes_old_links(client, records):
    path = service.OUTPUTS / "run-12345678" / "result.jpg"
    path.parent.mkdir()
    path.write_bytes(b"stale")
    service.SESSION.set_output(records, path)
    with patch.object(service, "_remove_output_dir", return_value=False):
        assert not service.cleanup_analysis(records)["cleared"]
    assert client(f"/api/output-image?analysis={records}")[0] >= 400
    assert service.cleanup_analysis(records)["cleared"]


@pytest.fixture
def example(records, monkeypatch):
    """Run the actual process/HTTP/report path with deterministic detector evidence."""
    buf = BytesIO()
    Image.new("RGB", (32, 32), "navy").save(buf, "PNG")
    raw = buf.getvalue()
    data = SimpleNamespace(
        metadata_verified_sha256=hashlib.sha256(raw).hexdigest(),
        verification={"image_id": "img", "plan_revision": 1, "disposal_state": "passed", "checks": [
            {"region_id": "manual-001", "method": "solid_black_region", "status": "passed"}
        ], "residuals": []},
        full_recheck={"image_id": "img", "warnings": [], "detections": [], "unplanned": [],
                      "unplanned_count": 0, "retained_count": 0},
        probe=("completed", []),
        request={"analysis_id": records, "source_id": "upload:" + records, "selected_ids": [],
                 "revision": 1, "manual_boxes": [{"bbox": [2, 2, 10, 10], "method": "solid"}]},
        raw=raw,
    )

    def export(*args, output_dir, **kwargs):
        path = output_dir / ("photocheck-" + "c" * 32 + ".png")
        path.write_bytes(raw)
        data.export = SimpleNamespace(
            output_path=path, output_sha256=hashlib.sha256(raw).hexdigest(),
            source_sha256="original", source_format="JPEG", pixel_mean_abs_diff=2,
        )
        return data

    monkeypatch.setattr(service, "_EXIFTOOL", "mock-tool")
    monkeypatch.setattr(service, "ingest_image", lambda *a, **kw: nullcontext(
        SimpleNamespace(source_sha256="original")))
    monkeypatch.setattr(service, "build_redaction_plan", lambda *a, revision, manual_regions, **kw: {
        "items": [dict(box, finding_id=None) for box in manual_regions], "revision": revision,
    })
    monkeypatch.setattr(service, "process_and_export", export)
    monkeypatch.setattr(service, "_find_uncovered_qr_like", lambda *a, **kw: data.probe)
    return data


def generate(client, example):
    status, raw = client("/api/process", example.request)
    assert status == 200, raw
    report = json.loads(raw)
    assert "output_path" not in report
    return report, {"analysis_id": report["analysis_id"], "export_id": report["export_id"],
                    "revision": report["plan_revision"], "sha256": report["export"]["sha256"]}


def assert_gates(client, item, expected, raw):
    with patch.object(service.os, "startfile", create=True) as start:
        status, body = client("/api/download", item)
        batch, archive = client("/api/batch", {"items": [item]})
        reveal, response = client("/api/reveal", item)
        if expected:
            assert status == batch == reveal == 200
            assert body == raw
            with ZipFile(BytesIO(archive)) as bundle:
                assert bundle.namelist() == ["photo-01.png"]
                assert bundle.read("photo-01.png") == raw
            assert json.loads(response) == {"opened": True}
            start.assert_called_once()
        else:
            assert all(code in (400, 404) for code in (status, batch, reveal))
            assert raw not in body and not archive.startswith(b"PK")
            start.assert_not_called()


@pytest.mark.parametrize("scenario,state,mode", [
    ("clean", "passed", "ready"), ("retained", "passed", "confirm"),
    ("uncertain", "pending", "confirm"), ("warning", "pending", "confirm"),
    ("text", "pending", "confirm"), ("qr", "failed", "blocked"),
    ("shape", "failed", "blocked"), ("probe", "pending", "blocked"),
    ("not_run", "failed", "blocked"), ("missing", "failed", "blocked"),
    ("inconsistent", "failed", "blocked"), ("no_scan", "pending", "blocked"),
    ("no_tool", "pending", "blocked"), ("wrong_image", "pending", "blocked"),
    ("stale_checks", "failed", "blocked"), ("duplicate_qr", "failed", "blocked"),
    ("wrong_digest", "pending", "blocked"), ("missing_metadata", "pending", "blocked"),
])
def test_one_decision_across_all_routes(scenario, state, mode, client, records, example, monkeypatch):
    if scenario in {"retained", "duplicate_qr"}:
        det = {"id": "qr", "kind": "qr", "subtype": "qr_unknown", "bbox": [12, 12, 16, 16]}
        session = service.SESSION
        session.analyses[records] = replace(session.analyses[records], detections=(det,))
        if scenario == "duplicate_qr":
            example.full_recheck.update(detections=[det, dict(det, id="extra")], retained_count=2)
    elif scenario == "stale_checks":
        example.verification["plan_revision"] = 2
    elif scenario == "uncertain":
        example.verification["checks"][0]["status"] = "not_applicable"
        example.verification["disposal_state"] = "pending"
    elif scenario == "warning":
        example.full_recheck["warnings"] = ["face unavailable"]
    elif scenario in {"text", "qr"}:
        hits = [{"kind": scenario}]
        example.full_recheck.update(detections=hits, unplanned=hits, unplanned_count=1)
    elif scenario == "shape":
        example.probe = ("completed", [[1, 1, 5, 5]])
    elif scenario == "probe":
        example.probe = ("failed", [])
    elif scenario == "not_run":
        example.verification["checks"][0]["status"] = "not_run"
        example.verification["disposal_state"] = "failed"
    elif scenario == "missing":
        example.verification = None
    elif scenario == "inconsistent":
        example.verification["checks"][0]["region_id"] = "other"
    elif scenario == "no_scan":
        example.full_recheck = None
    elif scenario == "no_tool":
        monkeypatch.setattr(service, "_EXIFTOOL", None)
    elif scenario == "wrong_image":
        example.full_recheck["image_id"] = "different"
    elif scenario == "wrong_digest":
        example.metadata_verified_sha256 = "stale"
    elif scenario == "missing_metadata":
        del example.metadata_verified_sha256

    report, item = generate(client, example)
    saved = json.loads(client(report["reports"]["json"])[1])
    text = client(report["reports"]["txt"])[1].decode()
    assert not {"analysis_id", "output_path", "export_id", "reports", "output_url"} & saved.keys()
    assert saved["delivery"] == report["delivery"]
    assert saved["metadata"] == report["metadata"]
    if scenario in {"wrong_digest", "missing_metadata", "no_tool"}:
        assert saved["metadata"]["output"] is None
        assert "未完成核验" in text and "副本经 ExifTool 回读" not in text
    assert saved["region_state"] == report["region_state"]
    assert saved["disposal_state"] == report["disposal_state"] == state
    assert report["delivery"]["mode"] == mode
    assert {"ready": "可保存副本", "confirm": "须人工核对后确认", "blocked": "暂停交付"}[mode] in text
    assert all(reason in text for reason in report["delivery"]["reasons"])
    url = f"/api/preview?analysis={records}&export_id={item['export_id']}"
    if mode == "blocked":
        assert report["output_url"] is None and client(url)[0] >= 400
    else:
        status, preview = client(url)
        assert status == 200 and (preview == example.raw) == (mode == "ready")
        assert Image.open(BytesIO(preview)).size == (32, 32)
    assert_gates(client, item, mode == "ready", example.raw)
    if mode == "confirm":
        assert_gates(client, dict(item, confirmed=1), False, example.raw)
    assert_gates(client, dict(item, confirmed=True), mode != "blocked", example.raw)


def assert_expired(client, report, item, example):
    for route in (report["output_url"], *report["reports"].values()):
        assert client(route)[0] in (400, 404)
    assert_gates(client, item, False, example.raw)


def test_zip_failure_identifies_selected_index_without_file_details(client, records, example):
    _, item = generate(client, example)
    path = service.SESSION.published[records].txt_path
    path.write_bytes(b"unrelated")
    status, body = client("/api/batch", {"items": [item]})
    assert status == 400
    assert json.loads(body) == {
        "error": "未生成 ZIP，所选第 1 张需要重新生成并再次确认",
        "item_index": 0, "recovery": "regenerate",
    }
    assert records.encode() not in body and path.name.encode() not in body
    _, fresh = generate(client, example)
    assert client("/api/batch", {"items": [fresh]})[0] == 200


@pytest.mark.parametrize("cause", ["expired", "missing", "changed", "replaced"])
def test_individual_delivery_recovery(client, records, example, cause):
    report, item = generate(client, example)
    session = service.SESSION
    path = session.published[records].txt_path
    if cause == "expired":
        session.analyses[records] = replace(session.analyses[records], created_at=0)
    elif cause == "missing":
        path.unlink()
    elif cause == "changed":
        path.write_bytes(b"unrelated")
    else:
        generate(client, example)
    for route in ("/api/download", "/api/reveal", report["output_url"], *report["reports"].values()):
        status, body = client(route, item if route in ("/api/download", "/api/reveal") else None)
        assert status == 400
        assert json.loads(body)["recovery"] == ("redetect" if cause == "expired" else "regenerate")
        assert records.encode() not in body and path.name.encode() not in body


def test_missing_confirmation_does_not_expire_a_valid_copy(client, example):
    example.full_recheck["warnings"] = ["face unavailable"]
    report, item = generate(client, example)
    assert report["delivery"]["mode"] == "confirm"
    status, body = client("/api/download", dict(item, confirmed=False))
    assert status == 400 and "recovery" not in json.loads(body)
    assert client("/api/download", dict(item, confirmed=True))[0] == 200


def evict_cleanup_receipt(key):
    """Keep an old tab open while 24 other synthetic uploads fill both queues."""
    session = service.SESSION
    original = session.analyses[key]
    for n in range(1, 25):
        other = f"{n:032x}"
        path = service.UPLOADS / (other + ".jpg")
        path.write_bytes(b"local-only")
        session.add(replace(original, id=other, source_id="upload:" + other, path=path))
    assert key not in session.analyses and key not in session.cleared_ids
    assert len(session.analyses) == 8 and len(session.cleared_ids) == 16


def test_cleanup_distinguishes_evicted_receipt_from_confirmed_deletion(client, records, example):
    _, item = generate(client, example)
    evict_cleanup_receipt(records)
    status, body = client("/api/download", item)
    assert status == 400 and json.loads(body)["recovery"] == "redetect"
    for _ in range(2):
        status, body = client("/api/cleanup", {"analysis_id": records})
        assert status == 200
        assert json.loads(body) == {"cleared": False, "already_cleared": False, "unknown": True}
    status, body = client("/api/cleanup", {"analysis_id": f"{1:032x}"})
    assert status == 200 and json.loads(body)["already_cleared"]
    assert len(service.SESSION.analyses) == 8


def test_fresh_session_cannot_confirm_or_delete_an_old_upload(client, records, monkeypatch):
    original = service.SESSION.analyses[records].path
    monkeypatch.setattr(service, "SESSION", service.Session())
    status, body = client("/api/cleanup", {"analysis_id": records})
    assert status == 200 and json.loads(body) == {
        "cleared": False, "already_cleared": False, "unknown": True}
    assert original.read_bytes() == b"local-only"


def test_expired_detection_requires_a_new_review_and_keeps_cleanup_available(client, records, example):
    _, item = generate(client, example)
    session = service.SESSION
    session.analyses[records] = replace(session.analyses[records], created_at=0)
    for route, payload in (("/api/batch", {"items": [item]}), ("/api/process", example.request)):
        status, body = client(route, payload)
        assert status == 400 and json.loads(body)["recovery"] == "redetect"
    assert service.cleanup_analysis(records)["cleared"]
    status, body = client("/api/batch", {"items": [item]})
    assert status == 400 and json.loads(body)["recovery"] == "redetect"
    assert service.cleanup_analysis(records)["already_cleared"]


def test_regenerate_identical_bytes_rejects_old_requests_and_late_revoke(client, example):
    old, first = generate(client, example)
    new, second = generate(client, example)
    assert first["sha256"] == second["sha256"] and first["export_id"] != second["export_id"]
    assert_expired(client, old, first, example)
    assert client("/api/revoke", first)[0] == 200
    assert_gates(client, second, True, example.raw)
    for changes in ({"revision": True}, {"revision": 2}, {"sha256": "other"}, {"analysis_id": ""}):
        assert_gates(client, dict(second, **changes), False, example.raw)
    assert client("/api/revoke", second)[0] == 200
    assert_expired(client, new, second, example)


@pytest.mark.parametrize("field", ["image", "json_path", "txt_path"])
def test_changed_or_missing_file_invalidates_entire_export(client, records, example, field):
    report, item = generate(client, example)
    path = getattr(service.SESSION.published[records], field)
    path.write_bytes(b"unrelated")
    assert_expired(client, report, item, example)
    path.unlink()
    assert_expired(client, report, item, example)


def test_input_or_report_failure_never_publishes_partial_work(client, records, example):
    assert "work" not in json.loads(client("/api/status")[1])
    report, item = generate(client, example)
    for changes in ({"analysis_id": None}, {"selected_ids": ["unknown"]}, {"selected_ids": "x"},
                    {"manual_boxes": [{"bbox": [1, 2, 3, 4], "method": "private-label"}]}):
        status, body = client("/api/process", dict(example.request, revision=2, **changes))
        assert status == 400 and b"private-label" not in body
    assert_gates(client, item, True, example.raw)
    with patch.object(service, "_write_reports", side_effect=OSError("private-path")):
        status, body = client("/api/process", example.request)
        assert status >= 400 and b"private-path" not in body
    assert_expired(client, report, item, example)
    session = service.SESSION
    session.analyses[records] = replace(session.analyses[records], source_sha256="changed")
    status, body = client("/api/process", example.request)
    assert status == 400 and json.loads(body)["recovery"] == "redetect"
    session.analyses[records].path.unlink()
    status, body = client("/api/process", example.request)
    assert status == 400 and json.loads(body)["recovery"] == "redetect"
    assert not list(service.OUTPUTS.iterdir()) and not session.published


@pytest.mark.parametrize("expire", [True, False])
def test_failed_cleanup_withdraws_source_and_export_until_retry(client, records, example, expire):
    report, item = generate(client, example)
    session = service.SESSION
    source = f"/api/source-image?source=upload:{records}&analysis={records}"
    assert client(source)[0] == 200
    mine = session.outputs[records].parent / "saved.png"
    mine.write_bytes(b"keep")
    with patch.object(service, "_remove_output_dir", return_value=False):
        if expire:
            session.analyses[records] = replace(session.analyses[records], created_at=0)
            service.purge_stale_work()
        else:
            assert not service.cleanup_analysis(records)["cleared"]
        status, body = client("/api/cleanup", {"analysis_id": records})
        assert status == 200 and json.loads(body) == {"cleared": False}
    assert client(source)[0] >= 400
    assert_expired(client, report, item, example)
    assert service.cleanup_analysis(records)["cleared"]
    assert not list(service.UPLOADS.iterdir())
    assert list(mine.parent.iterdir()) == [mine] and mine.read_bytes() == b"keep"


@pytest.mark.parametrize("capacity", [1, 2])
def test_shared_upload_outlives_first_record_even_at_capacity(records, capacity):
    session = service.SESSION
    session.max_analyses = capacity
    other = replace(session.analyses[records], id="new")
    session.add(other)
    if capacity > 1:
        assert session.cleanup(records)["cleared"]
    assert other.path.read_bytes() == b"local-only"
    assert session.cleanup("new")["cleared"]
    assert not other.path.exists()


def test_stale_sweep_removes_owned_files_only(records):
    folder = service.OUTPUTS / "run-abcde123"
    folder.mkdir()
    owned = folder / ("photocheck-" + "a" * 32 + ".jpg")
    recent = folder / ("photocheck-" + "b" * 32 + ".png")
    unrelated = [folder / "report.json", folder / "report.txt", folder / "saved.jpg"]
    old = time.time() - 48 * 3600
    recent.touch()
    for path in [owned, *unrelated]:
        path.write_bytes(b"test")
        os.utime(path, (old, old))
    os.utime(folder, (old, old))
    service.purge_stale_work()
    assert not owned.exists() and recent.exists()
    assert all(path.read_bytes() == b"test" for path in unrelated)


def test_restart_sweep_recognizes_both_reports_and_preserves_subfolders(client, example):
    report, _ = generate(client, example)
    folder = service.SESSION.outputs[report["analysis_id"]].parent
    mine = folder / "saved"
    mine.mkdir()
    copy = mine / "copy.png"
    copy.write_bytes(example.raw)
    service.SESSION.clear()
    for path in [*folder.iterdir(), folder]:
        os.utime(path, (1, 1))
    service.purge_stale_work()
    assert list(folder.iterdir()) == [mine]
    assert copy.read_bytes() == example.raw


def test_verified_streams_do_not_read_whole_export_or_serve_a_changed_copy(client, example, records, monkeypatch):
    report, item = generate(client, example)
    photo = service.SESSION.published[records].image
    original_read = Path.read_bytes
    sent = []
    send = server.Handler._send

    def bounded_read(path):
        assert path != photo
        return original_read(path)

    def capture(handler, status, body, mime):
        if status == 200 and mime in ("image/png", "application/zip"):
            assert not isinstance(body, bytes)
            sent.append(body)
        return send(handler, status, body, mime)

    monkeypatch.setattr(server, "SPOOL_LIMIT", 1)
    monkeypatch.setattr(Path, "read_bytes", bounded_read)
    monkeypatch.setattr(server.Handler, "_send", capture)
    assert client(report["output_url"]) == (200, example.raw)
    assert client("/api/download", item) == (200, example.raw)
    status, data = client("/api/batch", {"items": [item]})
    assert status == 200 and ZipFile(BytesIO(data)).read("photo-01.png") == example.raw
    assert len(sent) == 3
    photo.write_bytes(example.raw[:-1] + bytes([example.raw[-1] ^ 1]))
    for route, body in [(report["output_url"], None), ("/api/download", item), ("/api/batch", {"items": [item]})]:
        status, data = client(route, body)
        assert status == 400 and json.loads(data)["recovery"] == "regenerate"
    assert len(sent) == 3 and all(stream.closed for stream in sent)


@pytest.mark.parametrize("route", ["/api/download", "/api/batch"])
def test_interrupted_download_closes_spool_and_preserves_retry(client, example, monkeypatch, route):
    _, item = generate(client, example)
    body = item if route == "/api/download" else {"items": [item]}
    streams = []

    def disconnect(source, target, **kwargs):
        streams.append(source)
        raise ConnectionResetError()

    handler = object.__new__(server.Handler)
    handler.send_response = handler.send_header = handler.end_headers = lambda *args: None
    handler.wfile = BytesIO()
    with monkeypatch.context() as patcher:
        patcher.setattr(server.shutil, "copyfileobj", disconnect)
        handler._download(route, body)
    assert handler.close_connection and len(streams) == 1 and streams[0].closed
    assert client(route, body)[0] == 200


def interrupted_post(route, data, extra_length=0):
    handler = object.__new__(server.Handler)
    handler._trusted = lambda: True
    handler.path = route
    handler.headers = {"Content-Length": str(len(data) + extra_length)}
    handler.rfile = BytesIO(data)
    statuses = []
    handler.send_response = statuses.append
    handler.send_header = handler.end_headers = lambda *args: None
    handler.wfile = BytesIO()
    with patch.object(handler.wfile, "write", side_effect=ConnectionResetError()):
        handler.do_POST()
    assert handler.close_connection
    assert len(statuses) == 1
    return statuses[0]


def test_lost_processing_response_discards_only_its_copy(client, example, records):
    interrupted_post("/api/process", json.dumps(example.request).encode())
    session = service.SESSION
    assert records in session.analyses and records not in session.published
    assert not list(service.OUTPUTS.iterdir())
    _, old = generate(client, example)
    _, current = generate(client, example)
    session.invalidate_results(records, expected_export=old["export_id"])
    assert client("/api/download", current) == (200, example.raw)


@pytest.mark.parametrize("route", ["/api/upload", "/api/analyze-upload"])
def test_interrupted_upload_keeps_other_records_and_drops_private_copy(records, example, monkeypatch, route):
    session = service.SESSION
    before = set(service.UPLOADS.iterdir())
    calls = []

    def detect(source_id):
        calls.append(True)
        session.add(replace(session.analyses[records], id="new", source_id=source_id,
                            path=service.resolve_source(source_id)))
        return {"analysis_id": "new"}

    monkeypatch.setattr(service, "detect", detect)
    with patch.object(service, "store_upload", wraps=service.store_upload) as save:
        interrupted_post(route, example.raw, extra_length=1)
        save.assert_not_called()
        interrupted_post(route, example.raw)
        save.assert_called_once()
    assert len(calls) == int(route.endswith("analyze-upload"))
    assert set(service.UPLOADS.iterdir()) == before and list(session.analyses) == [records]


def test_interrupted_step_detection_can_retry_then_remove_last_copy(client, records, example, monkeypatch):
    assert service.cleanup_analysis(records)["cleared"]
    session = service.SESSION
    source = service.save_upload("", example.raw)
    path = service.resolve_source(source)
    request = {"source_id": source}
    ingested = SimpleNamespace(descriptor={"image_id": "img", "width": 32, "height": 32},
                               detections=(), image=object())
    monkeypatch.setattr(service, "ingest_image", lambda *a, **kw: nullcontext(ingested))
    monkeypatch.setattr(service.metadata_review, "categories", lambda image: ())
    monkeypatch.setattr(service, "analyze_a", lambda *a: SimpleNamespace(
        detections=(), timings_ms={}, warnings=()))

    assert interrupted_post("/api/detect", json.dumps(request).encode()) == 200
    assert path.read_bytes() == example.raw
    assert not session.analyses and session.last_analysis_id is None
    assert list(session.cleared_ids) == [records]
    status, body = client("/api/detect", request)
    assert status == 200
    key = json.loads(body)["analysis_id"]
    assert list(session.analyses) == [key]
    # A lost response for the same upload must not retire a previous tab.
    assert interrupted_post("/api/detect", json.dumps(request).encode()) == 200
    assert list(session.analyses) == [key] and session.last_analysis_id == key
    assert session.get(source, key).path.read_bytes() == example.raw
    status, body = client("/api/cleanup", {"analysis_id": key})
    assert status == 200 and json.loads(body)["cleared"]
    assert not session.analyses and not list(service.UPLOADS.iterdir())


@pytest.mark.parametrize("route", ["/api/upload", "/api/analyze-upload"])
def test_interrupted_cross_format_collision_preserves_active_upload(records, example, monkeypatch, route):
    session = service.SESSION
    analysis = session.analyses[records]
    before = analysis.path.read_bytes()
    monkeypatch.setattr(service.uuid, "uuid4", lambda: SimpleNamespace(hex=records))
    assert interrupted_post(route, example.raw) == 409
    assert session.get(analysis.source_id, records).path.is_file()
    assert service.resolve_source(analysis.source_id).read_bytes() == before
    assert list(service.UPLOADS.iterdir()) == [analysis.path]


@pytest.mark.parametrize("suffix", [".jpg", ".webp", ".bmp", ".name"])
def test_upload_key_collision_rejects_other_formats_before_detection(records, example, monkeypatch, suffix):
    key = "b" * 32
    other = service.UPLOADS / (key + suffix)
    other.write_bytes(b"keep")
    monkeypatch.setattr(service.uuid, "uuid4", lambda: SimpleNamespace(hex=key))
    with patch.object(service, "detect") as detect, pytest.raises(FileExistsError):
        service.detect_upload(example.raw)
    detect.assert_not_called()
    assert other.read_bytes() == b"keep" and not other.with_suffix(".png").exists()


def test_lost_upload_response_uses_the_actual_path_even_if_a_sibling_appears(records, example):
    handler = object.__new__(server.Handler)
    handler.rfile = BytesIO(example.raw)
    paths = []

    def disconnect(result):
        assert set(result) == {"source_id"}
        created = service.resolve_source(result["source_id"])
        other = created.with_suffix(".jpg")
        other.write_bytes(b"keep")
        paths.extend([created, other])
        return False

    handler._json = disconnect
    handler._upload(len(example.raw), analyze=False)
    created, other = paths
    assert not created.exists() and other.read_bytes() == b"keep"


def test_ambiguous_legacy_upload_id_never_selects_by_suffix_order(records, example):
    old = service.SESSION.analyses[records]
    second = old.path.with_suffix(".png")
    second.write_bytes(example.raw)
    with pytest.raises(ValueError, match="冲突"):
        service.resolve_source(old.source_id)
    assert old.path.read_bytes() == b"local-only" and second.read_bytes() == example.raw


def test_busy_upload_rejected_before_buffering_and_truncated_body_releases_slot(records):
    handler = object.__new__(server.Handler)
    handler.rfile = BytesIO(b"partial")
    with server.UPLOAD_SLOT, patch.object(handler, "_error") as error:
        handler._upload(100, analyze=True)
        assert error.call_args.args[0] == 429 and handler.rfile.tell() == 0
    with pytest.raises(ValueError, match="接收不完整"):
        handler._upload(100, analyze=True)
    assert server.UPLOAD_SLOT.acquire(blocking=False)
    server.UPLOAD_SLOT.release()
    assert list(service.SESSION.analyses) == [records]


def test_sweep_retries_interrupted_cleanup_without_expiring_a_live_neighbor(client, records, example):
    generate(client, example)
    session = service.SESSION
    live = replace(session.analyses[records], id="also-open")
    session.add(live)
    with patch.object(service, "_remove_output_dir", return_value=False):
        assert not service.cleanup_analysis(records)["cleared"]
        assert service.purge_stale_work() == 0
    assert service.purge_stale_work() == 1
    assert service.cleanup_analysis(records)["already_cleared"]
    assert session.get(live.source_id, live.id) == live and live.path.is_file()
    assert not list(service.OUTPUTS.iterdir())


def test_incomplete_upload_write_and_collision_never_remove_existing_files(records, example, monkeypatch):
    original = service.SESSION.analyses[records].path
    before = set(service.UPLOADS.iterdir())
    real_open = Path.open

    def short_write(path, mode="r", *args, **kwargs):
        stream = real_open(path, mode, *args, **kwargs)
        if mode == "xb":
            write = stream.write
            stream.write = lambda data: write(data[:3])
        return stream

    monkeypatch.setattr(Path, "open", short_write)
    with pytest.raises(OSError):
        service.save_upload("", example.raw)
    assert set(service.UPLOADS.iterdir()) == before
    old = original.with_suffix(".png")
    old.write_bytes(b"keep")
    monkeypatch.setattr(service.uuid, "uuid4", lambda: SimpleNamespace(hex=records))
    with pytest.raises(FileExistsError):
        service.save_upload("", example.raw)
    assert old.read_bytes() == b"keep"


def test_registration_failure_leaves_no_run_directory(records, example):
    with patch.object(service.SESSION, "set_output", side_effect=RuntimeError("expired")):
        with pytest.raises(RuntimeError):
            service.process(**example.request)
    assert not list(service.OUTPUTS.iterdir())
