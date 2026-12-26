"""Batch downloads contain verified generated images only."""

import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from app import service


class BatchExportTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        session = service.Session()
        self.enterContext(patch.object(service, "SESSION", session))
        self.items = []
        for key in ("first", "second"):
            output = self.root / f"{key}.jpg"
            output.write_bytes(key.encode())
            digest = hashlib.sha256(output.read_bytes()).hexdigest()
            report = self.root / f"{key}.json"
            report.write_text(json.dumps({
                "qr_probe_status": "completed", "undecoded_qr": [],
                "export": {"sha256": digest}, "plan_revision": 3, "disposal_state": "passed",
            }), encoding="utf-8")
            text = self.root / f"{key}.txt"
            text.write_bytes(b"txt")
            session.add(service.Analysis(key, "sample:test", output, {}, (), {}, ()))
            session.accept_revision(key, 3, "test")
            session.set_output(key, output)
            snapshot = service.delivery.Export.capture(
                {"plan_revision": 3, "delivery": {"mode": "ready"}, "export": {"sha256": digest}},
                output, {"json": report, "txt": text},
            )
            session.publish(key, snapshot)
            self.items.append({"analysis_id": key, "revision": 3, "sha256": digest,
                               "export_id": snapshot.id})

    def test_only_selected_outputs_in_review_order(self):
        data = BytesIO()
        service.write_batch_zip(self.items[::-1], data)
        with ZipFile(data) as archive:
            self.assertEqual(archive.namelist(), ["photo-01.jpg", "photo-02.jpg"])
            self.assertEqual(archive.read("photo-01.jpg"), b"second")
            self.assertEqual(archive.read("photo-02.jpg"), b"first")

    def test_invalid_selections_rejected(self):
        first = self.items[0]
        for items in ([], [first, first], [first] * 9, [{}], [None],
                      [dict(first, revision=2)], [dict(first, sha256="stale")]):
            with self.subTest(items=items), self.assertRaises(ValueError):
                service.write_batch_zip(items, BytesIO())

    def test_changed_or_missing_output_aborts_whole_batch(self):
        path = self.root / "second.jpg"
        path.write_bytes(b"modified")
        for missing in (False, True):
            if missing:
                path.unlink()
            stream = BytesIO()
            with self.assertRaises(service.BatchItemError) as failure:
                service.write_batch_zip(self.items, stream)
            self.assertEqual((failure.exception.index, failure.exception.recovery), (1, "regenerate"))
            self.assertEqual(stream.getvalue(), b"")
            service.write_batch_zip(self.items[:1], stream)
            with ZipFile(stream) as archive:
                self.assertEqual(archive.read("photo-01.jpg"), b"first")

    def test_large_member_streams_without_reading_whole_file(self):
        snapshot = service.SESSION.published["first"]
        raw = bytes(range(256)) * 3100 + b"tail"
        snapshot.image.write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        service.SESSION.publish("first", replace(snapshot, sha256=sha))
        request = dict(self.items[0], sha256=sha)
        stream = BytesIO()
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read")):
            service.write_batch_zip([request], stream)
            self.assertEqual(service.SESSION.read_export(request, "reveal")[1], b"")
        with ZipFile(stream) as archive:
            self.assertEqual(archive.read("photo-01.jpg"), raw)
        snapshot.image.write_bytes(raw[:-1] + b"x")
        with self.assertRaises(service.BatchItemError):
            service.write_batch_zip([request], BytesIO())

    def test_storage_error_does_not_invalidate_review(self):
        class Full(BytesIO):
            def write(self, data):
                if self.tell() > 0:
                    raise OSError("no space")
                return super().write(data)

        stream = Full()
        with self.assertRaises(OSError):
            service.write_batch_zip(self.items, stream)
        self.assertEqual(stream.getvalue(), b"")
        service.write_batch_zip(self.items, BytesIO())

    def test_failed_review_is_excluded(self):
        path = self.root / "first.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        report["disposal_state"] = "failed"
        path.write_text(json.dumps(report), encoding="utf-8")
        with self.assertRaises(ValueError):
            service.write_batch_zip(self.items, BytesIO())

    def test_zip_rechecks_qr_evidence_even_if_old_report_says_passed(self):
        path = self.root / "first.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        for evidence in (
            {"qr_probe_status": "failed"}, {"qr_probe_status": "skipped"},
            {"undecoded_qr": [[1, 2, 3, 4]]}, {"full_recheck": {"unplanned": [{"kind": "qr"}]}},
        ):
            path.write_text(json.dumps({**report, **evidence}), encoding="utf-8")
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                service.write_batch_zip(self.items, BytesIO())

    def test_failed_detection_removes_upload(self):
        source = (service.SAMPLES_DIR / "demo-01.jpg").read_bytes()
        with patch.object(service, "UPLOADS", self.root), patch.object(
            service, "detect", side_effect=RuntimeError
        ):
            before = set(self.root.iterdir())
            with self.assertRaises(RuntimeError):
                service.detect_upload(source)
            self.assertEqual(before, set(self.root.iterdir()))
