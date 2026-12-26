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
        self.enterContext(patch.object(service, "_EXIFTOOL", Path("mock-tool")))
        self.enterContext(patch.object(service, "UPLOADS", root / "uploads"))
        self.enterContext(patch.object(service, "OUTPUTS", root / "outputs"))
        service.UPLOADS.mkdir()
        self.source = service.UPLOADS / "copy.jpg"
        self.source.touch()
        self.output = service.OUTPUTS / "run-00000001" / "result.jpg"
        self.output.parent.mkdir(parents=True)
        self.output.touch()
        self.analysis = service.Analysis(
            "one", "upload:one", self.source, {"width": 80, "height": 80, "image_id": "i"}, (), {}, (),
            metadata_categories=(),
        )
        self.session.add(self.analysis)
        self.session.set_output("one", self.output)

    def run_review(
        self, probe, boxes, expected, initial="passed", unplanned=(),
        detections=(), selected_ids=(), plan_items=None, residuals=(),
    ):
        digest = hashlib.sha256(b"export").hexdigest()
        if detections:
            self.session.analyses["one"] = service.Analysis(
                "one", "upload:one", self.source, self.analysis.descriptor,
                tuple(detections), {}, (), metadata_categories=(),
            )

        def export(*args, output_dir, **kwargs):
            output = output_dir / "photo.jpg"
            output.write_bytes(b"export")
            return SimpleNamespace(
                metadata_verified_sha256=digest,
                export=SimpleNamespace(
                    output_path=output, output_sha256=digest, source_sha256="original",
                    source_format="JPEG", pixel_mean_abs_diff=1,
                ),
                verification={
                    "image_id": "i", "plan_revision": 1,
                    "disposal_state": initial, "residuals": list(residuals),
                    "checks": [{"region_id": r["id"], "status": "passed"} for r in regions],
                },
                full_recheck={"image_id": "i", "unplanned": list(unplanned), "warnings": [],
                              "detections": list(unplanned), "unplanned_count": len(unplanned),
                              "retained_count": 0},
            )

        if plan_items is None and initial != "not_applicable":
            plan_items = [[1, 1, 4, 4]]
        regions = (
            [
                {"id": f"redact:{i}", "finding_id": None, "bbox": bbox, "method": "solid"}
                for i, bbox in enumerate(plan_items)
            ]
            if plan_items is not None else []
        )
        with (
            patch.object(service, "ingest_image", return_value=nullcontext()),
            patch.object(
                service, "build_redaction_plan",
                return_value={"items": regions, "revision": 1},
            ),
            patch.object(service, "process_and_export", side_effect=export),
            patch.object(
                service, "_find_uncovered_qr_like", return_value=(probe, boxes)
            ) as probe_mock,
        ):
            result = service.process("upload:one", list(selected_ids), analysis_id="one", revision=1)

        self.assertEqual(result["disposal_state"], expected)
        self.last_probe_kwargs = probe_mock.call_args.kwargs
        saved = json.loads(self.session.report("json", "one").read_text(encoding="utf-8"))
        self.assertEqual(saved["disposal_state"], expected)
        self.assertEqual(saved["residuals"], list(residuals))
        text = self.session.report("txt", "one").read_text(encoding="utf-8")
        label = {
            "failed": "未通过", "pending": "部分待确认",
            "passed": "本次计划中待处理区域未发现残留", "not_applicable": "无需处置",
        }
        self.assertIn("处置状态：" + label[expected], text)
        items = [{"analysis_id": "one", "revision": 1, "sha256": digest,
                  "export_id": result["export_id"], "confirmed": True}]
        if expected in {"passed", "not_applicable"}:
            service.write_batch_zip(items, BytesIO())
        else:
            with self.assertRaises(ValueError):
                service.write_batch_zip(items, BytesIO())
        return result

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

    def test_all_retained_qr_is_not_applicable_and_zippable(self):
        det = {"id": "qr-keep", "kind": "qr", "subtype": "qr_link", "bbox": [10, 10, 30, 30]}
        retained_residual = {
            "region_id": None, "finding_id": "qr-keep", "reason": "retained",
            "kind": "qr", "subtype": "qr_link", "masked_summary": "qr/qr_link",
        }
        result = self.run_review(
            "completed", [], "not_applicable", initial="not_applicable",
            detections=[det], selected_ids=[], residuals=[retained_residual],
        )
        self.assertEqual(result["decisions"], {"redact": 0, "retain": 1})
        passed_dets = self.last_probe_kwargs["detections"]
        self.assertEqual(len(passed_dets), 1)
        self.assertEqual(passed_dets[0]["id"], "qr-keep")
        self.assertEqual(passed_dets[0]["bbox"], [7, 7, 36, 36])
        self.assertEqual(
            self.last_probe_kwargs["decisions"][0]["action"], "retain"
        )
        self.assertEqual(result["residuals"][0]["reason"], "retained")

    def test_retained_qr_does_not_block_other_passed_redactions(self):
        qr = {"id": "qr-keep", "kind": "qr", "subtype": "qr_link", "bbox": [50, 10, 25, 25]}
        text = {"id": "text-1", "kind": "text", "subtype": "phone", "bbox": [10, 10, 30, 20]}
        self.run_review(
            "completed", [], "passed", initial="passed",
            detections=[qr, text], selected_ids=["text-1"],
            plan_items=[[10, 10, 30, 20]],
        )
        actions = {
            d["finding_id"]: d["action"] for d in self.last_probe_kwargs["decisions"]
        }
        self.assertEqual(actions, {"qr-keep": "retain", "text-1": "redact"})

    def test_retained_qr_with_unfinished_probe_stays_pending_not_failed(self):
        det = {"id": "qr-keep", "kind": "qr", "subtype": "qr_link", "bbox": [10, 10, 30, 30]}
        for status in ("failed", "skipped"):
            with self.subTest(status=status):
                self.run_review(
                    status, [], "pending", initial="not_applicable",
                    detections=[det], selected_ids=[],
                )

    def test_real_shape_probe_excludes_retained_qr_end_to_end(self):
        import qrcode

        buf = BytesIO()
        image = qrcode.make("retained-qr-regression")
        image.save(buf, format="PNG")
        payload = buf.getvalue()
        w, h = image.size
        det = {"id": "qr-keep", "kind": "qr", "subtype": "qr_unknown", "bbox": [0, 0, w, h]}
        retained_residual = {
            "region_id": None, "finding_id": "qr-keep", "reason": "retained",
            "kind": "qr", "subtype": "qr_unknown", "masked_summary": "qr/qr_unknown",
        }
        digest = hashlib.sha256(payload).hexdigest()

        def run_real_probe(selected_ids, initial, residuals):
            descriptor = {
                "width": w, "height": h, "image_id": self.analysis.descriptor["image_id"],
            }
            self.session.analyses["one"] = service.Analysis(
                "one", "upload:one", self.source, descriptor, (det,), {}, (), metadata_categories=(),
            )

            def export(*args, output_dir, **kwargs):
                output = output_dir / "photo.png"
                output.write_bytes(payload)
                return SimpleNamespace(
                    metadata_verified_sha256=digest,
                    export=SimpleNamespace(
                        output_path=output, output_sha256=digest, source_sha256="original",
                        source_format="PNG", pixel_mean_abs_diff=0,
                    ),
                    verification={
                        "image_id": "i", "plan_revision": args[1]["revision"],
                        "disposal_state": initial, "checks": [], "residuals": residuals,
                    },
                    full_recheck={"image_id": "i", "unplanned": [], "warnings": [],
                                  "detections": [], "unplanned_count": 0, "retained_count": 0},
                )

            with (
                patch.object(service, "ingest_image", return_value=nullcontext()),
                patch.object(
                    service, "build_redaction_plan",
                    side_effect=lambda *a, revision, **kw: {"items": [], "revision": revision},
                ),
                patch.object(service, "process_and_export", side_effect=export),
            ):
                return service.process("upload:one", selected_ids, analysis_id="one")

        result = run_real_probe([], "not_applicable", [retained_residual])
        self.assertEqual(result["qr_probe_status"], "completed")
        self.assertEqual(result["undecoded_qr"], [])
        self.assertEqual(result["disposal_state"], "not_applicable")
        saved = json.loads(self.session.report("json", "one").read_text(encoding="utf-8"))
        self.assertEqual(saved["disposal_state"], "not_applicable")
        self.assertIn(
            "处置状态：无需处置",
            self.session.report("txt", "one").read_text(encoding="utf-8"),
        )
        service.write_batch_zip(
            [{"analysis_id": "one", "revision": 1, "sha256": digest,
              "export_id": result["export_id"], "confirmed": True}], BytesIO()
        )

        # Without a retain Decision, the same real QR shape must fail and block ZIP.
        result = run_real_probe(["qr-keep"], "passed", [])
        self.assertEqual(result["qr_probe_status"], "completed")
        self.assertTrue(result["undecoded_qr"])
        self.assertEqual(result["disposal_state"], "failed")
        with self.assertRaises(ValueError):
            service.write_batch_zip(
                [{"analysis_id": "one", "revision": result["plan_revision"], "sha256": digest,
                  "export_id": result["export_id"], "confirmed": True}], BytesIO()
            )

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
        unlink = Path.unlink

        def fail_upload(path, **kwargs):
            if path == self.source:
                raise PermissionError
            unlink(path, **kwargs)

        with patch.object(Path, "unlink", fail_upload):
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
