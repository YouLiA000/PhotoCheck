"""Regression tests for verification and cleanup failures in the local app."""

import hashlib
import json
import tempfile
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from app import service


class ReviewFailures(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = service.Session(max_analyses=1)
        self.enterContext(patch.object(service, "SESSION", self.session))
        self.enterContext(patch.object(service, "UPLOADS", root / "uploads"))
        self.enterContext(patch.object(service, "OUTPUTS", root / "outputs"))
        service.UPLOADS.mkdir()
        self.source = service.UPLOADS / "copy.jpg"
        self.source.touch()
        self.output = service.OUTPUTS / "run-00000001" / "result.jpg"
        self.output.parent.mkdir(parents=True)
        self.output.touch()
        self.analysis = service.Analysis(
            "one", "upload:one", self.source, {"width": 80, "height": 80, "image_id": "i"}, (), {}, ()
        )
        self.session.add(self.analysis)
        self.session.set_output("one", self.output)

    def run_review(self, probe, boxes, expected, initial="passed", unplanned=()):
        digest = hashlib.sha256(b"export").hexdigest()

        def export(*args, output_dir, **kwargs):
            output = output_dir / "photo.jpg"
            output.write_bytes(b"export")
            return SimpleNamespace(
                export=SimpleNamespace(
                    output_path=output, output_sha256=digest, source_sha256="original",
                    source_format="JPEG", pixel_mean_abs_diff=1,
                ),
                verification={"disposal_state": initial, "checks": [], "residuals": []},
                full_recheck={"unplanned": unplanned, "warnings": []},
            )

        with (
            patch.object(service, "ingest_image", return_value=nullcontext()),
            patch.object(service, "build_redaction_plan", return_value={"items": [], "revision": 1}),
            patch.object(service, "process_and_export", side_effect=export),
            patch.object(service, "_find_uncovered_qr_like", return_value=(probe, boxes)),
        ):
            result = service.process("upload:one", [], analysis_id="one", revision=1)

        self.assertEqual(result["disposal_state"], expected)
        saved = json.loads(self.session.report("json", "one").read_text(encoding="utf-8"))
        self.assertEqual(saved["disposal_state"], expected)
        text = self.session.report("txt", "one").read_text(encoding="utf-8")
        label = {"failed": "未通过", "pending": "部分待确认", "passed": "本次计划中待处理区域未发现残留"}
        self.assertIn("处置状态：" + label[expected], text)
        items = [{"analysis_id": "one", "revision": 1, "sha256": digest}]
        if expected == "passed":
            service.write_batch_zip(items, BytesIO())
        else:
            with self.assertRaises(ValueError):
                service.write_batch_zip(items, BytesIO())

    def test_real_shape_probe_on_visible_code(self):
        import qrcode

        path = service.OUTPUTS / "visible.png"
        qrcode.make("synthetic-qr-check").save(path)
        status, boxes = service._find_uncovered_qr_like(path, {"items": []})
        self.assertEqual(status, "completed")
        self.assertTrue(boxes)
        self.run_review(status, boxes, "failed")

    def test_probe_failure_requires_review(self):
        self.run_review("failed", [], "pending")

    def test_skipped_probe_requires_review(self):
        self.run_review("skipped", [], "pending")

    def test_uncovered_qr_prevents_passing(self):
        self.run_review("completed", [[10, 10, 20, 20]], "failed")

    def test_unplanned_decoded_qr_also_fails(self):
        self.run_review("completed", [], "failed", unplanned=[{"kind": "qr"}])

    def test_probe_cannot_override_existing_failure(self):
        self.run_review("failed", [], "failed", initial="failed")

    def test_empty_plan_still_requires_probe(self):
        self.run_review("skipped", [], "pending", initial="not_applicable")

    def test_completed_clean_probe_preserves_pass(self):
        self.run_review("completed", [], "passed")

    def assert_retry_succeeds(self):
        self.assertIn("one", self.session.analyses)
        self.assertTrue(service.cleanup_analysis("one")["cleared"])
        self.assertNotIn("one", self.session.analyses)
        self.assertFalse(self.source.exists())
        self.assertFalse(self.source.with_suffix(".name").exists())
        self.assertFalse(self.output.parent.exists())

    def test_retry_output_directory_removal(self):
        with patch.object(service, "_remove_output_dir", return_value=False):
            self.assertFalse(service.cleanup_analysis("one")["cleared"])
        self.assertEqual(self.session.outputs["one"], self.output)
        self.assert_retry_succeeds()

    def test_retry_upload_after_output_already_removed(self):
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertFalse(service.cleanup_analysis("one")["cleared"])
        self.assertFalse(self.output.parent.exists())
        self.assertTrue(self.source.exists())
        self.assert_retry_succeeds()

    def test_retry_legacy_sidecar_only(self):
        sidecar = self.source.with_suffix(".name")
        sidecar.touch()
        unlink = Path.unlink

        def fail_sidecar(path, **kwargs):
            if path == sidecar:
                raise PermissionError
            unlink(path, **kwargs)

        with patch.object(Path, "unlink", fail_sidecar):
            self.assertFalse(service.cleanup_analysis("one")["cleared"])
        self.assertFalse(self.source.exists())
        self.assertTrue(sidecar.exists())
        self.assert_retry_succeeds()

    def test_lost_success_response_and_unknown_id_are_distinct(self):
        self.assertTrue(service.cleanup_analysis("one")["cleared"])
        self.assertTrue(service.cleanup_analysis("one")["already_cleared"])
        self.assertFalse(service.cleanup_analysis("unknown")["already_cleared"])

    def test_stale_output_stays_tracked_when_removal_fails(self):
        with patch.object(service, "_remove_output_dir", return_value=False):
            with self.assertRaises(RuntimeError):
                self.session.invalidate_results("one")
        self.assertEqual(self.session.outputs["one"], self.output)
        self.assert_retry_succeeds()

    def test_failed_eviction_keeps_retry_target(self):
        other = service.Analysis("two", "sample:two", Path("unused.jpg"), {}, (), {}, ())
        with patch.object(service, "_remove_output_dir", return_value=False):
            with self.assertRaises(RuntimeError):
                self.session.add(other)
        self.assertNotIn("two", self.session.analyses)
        self.assert_retry_succeeds()
