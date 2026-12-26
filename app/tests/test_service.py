from __future__ import annotations

import hashlib
import os
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

from app import service


class FakeIngested:
    def __init__(self, path: Path) -> None:
        self.descriptor = {
            "image_id": f"image-{path.stem}",
            "width": 100,
            "height": 80,
        }
        self.image = object()
        self.detections = ()

    def get_raw_metadata(self):
        return {}

    def __enter__(self) -> "FakeIngested":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class ServiceUploadTests(unittest.TestCase):
    def test_exiftool_override(self) -> None:
        with mock.patch.dict(os.environ, {"PHOTOCHECK_EXIFTOOL": __file__}):
            self.assertEqual(service.exiftool_path(), Path(__file__))

    def test_empty_upload_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "空"):
            service.save_upload("empty.png", b"")

    def test_common_consumer_formats_are_accepted(self) -> None:
        for image_format, suffix in (("WEBP", ".webp"), ("BMP", ".bmp")):
            with self.subTest(image_format=image_format):
                payload = BytesIO()
                Image.new("RGB", (8, 8), "white").save(payload, format=image_format)
                with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                    service, "UPLOADS", Path(tmp)
                ):
                    source_id = service.save_upload(
                        f"photo{suffix}", payload.getvalue()
                    )
                    self.assertTrue(service.resolve_source(source_id).name.endswith(suffix))

    def test_extension_comes_from_actual_format(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "white").save(payload, format="PNG")
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(service, "UPLOADS", Path(tmp)):
            source_id = service.save_upload("mislabeled.jpg", payload.getvalue())
            self.assertTrue(service.resolve_source(source_id).name.endswith(".png"))

            self.assertEqual(len(list(Path(tmp).iterdir())), 1)

    def test_stale_work_is_purged_but_recent_work_is_kept(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            uploads = root / "uploads"
            outputs = root / "outputs"
            uploads.mkdir()
            outputs.mkdir()
            old_upload = uploads / ("a" * 32 + ".jpg")
            new_upload = uploads / ("b" * 32 + ".jpg")
            old_output = outputs / "run-abcdef12"
            old_upload.write_bytes(b"old")
            new_upload.write_bytes(b"new")
            old_output.mkdir()
            old_time = time.time() - 48 * 3600
            unrelated = uploads / "saved.jpg"
            unrelated.touch()
            os.utime(unrelated, (old_time, old_time))
            os.utime(old_upload, (old_time, old_time))
            os.utime(old_output, (old_time, old_time))

            with (
                mock.patch.object(service, "UPLOADS", uploads),
                mock.patch.object(service, "OUTPUTS", outputs),
            ):
                removed = service.purge_stale_work(24)
            self.assertEqual(removed, 2)
            self.assertFalse(old_upload.exists())
            self.assertFalse(old_output.exists())
            self.assertTrue(new_upload.exists())
            self.assertTrue(unrelated.exists())


class QrReviewTests(unittest.TestCase):
    def test_missing_image_is_not_a_clean_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status, boxes = service._find_uncovered_qr_like(Path(tmp) / "missing.png", {})
        self.assertEqual((status, boxes), ("failed", []))

    def test_multiple_codes_and_partial_coverage(self) -> None:
        import numpy as np
        import cv2

        quad = np.array([[0, 0], [30, 0], [30, 30], [0, 30]])
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv2, "QRCodeDetector") as factory:
            path = Path(tmp) / "测试.png"
            Image.new("RGB", (100, 100)).save(path)
            factory.return_value.detectMulti.return_value = (True, np.array([quad, quad + 50]))
            plan = {"items": [{"bbox": [0, 0, 4, 4]}, {"bbox": [50, 50, 30, 30]}]}
            self.assertEqual(service._find_uncovered_qr_like(path, plan), ("completed", [[0, 0, 30, 30]]))

    def test_retained_qr_decisions_excluded_from_shape_probe(self) -> None:
        import numpy as np
        import cv2

        quads = np.array([
            [[10, 10], [40, 10], [40, 40], [10, 40]],    # retained QR
            [[60, 10], [90, 10], [90, 40], [60, 40]],    # redact QR whose mask missed
            [[10, 60], [40, 60], [40, 90], [10, 90]],    # QR shape over a retained text item
        ], dtype=np.float32)
        detections = [
            {"id": "qr-keep", "kind": "qr", "subtype": "qr_link", "bbox": [8, 8, 34, 34]},
            {"id": "qr-redact", "kind": "qr", "subtype": "qr_link", "bbox": [60, 10, 30, 30]},
            {"id": "text-keep", "kind": "text", "subtype": "phone", "bbox": [10, 60, 30, 30]},
        ]
        decisions = [
            {"finding_id": "qr-keep", "action": "retain"},
            {"finding_id": "qr-redact", "action": "redact"},
            {"finding_id": "text-keep", "action": "retain"},
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv2, "QRCodeDetector") as factory:
            path = Path(tmp) / "retained.png"
            Image.new("RGB", (120, 120), "white").save(path)
            factory.return_value.detectMulti.return_value = (True, quads)
            status, boxes = service._find_uncovered_qr_like(
                path, {"items": []}, detections=detections, decisions=decisions
            )
            self.assertEqual(status, "completed")
            self.assertEqual(boxes, [[60, 10, 30, 30], [10, 60, 30, 30]])

    def test_only_sufficient_overlap_with_retained_qr_is_excluded(self) -> None:
        import numpy as np
        import cv2

        quad = np.array([[[0, 0], [30, 0], [30, 30], [0, 30]]], dtype=np.float32)
        retained = [{"id": "qr-keep", "kind": "qr", "subtype": "qr_link", "bbox": [20, 20, 30, 30]}]
        decision = [{"finding_id": "qr-keep", "action": "retain"}]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv2, "QRCodeDetector") as factory:
            path = Path(tmp) / "partial.png"
            Image.new("RGB", (60, 60), "white").save(path)
            factory.return_value.detectMulti.return_value = (True, quad)
            # Intersection 100, union 800 -> IoU 0.125 < IOU_MATCH_THRESHOLD.
            self.assertEqual(
                service._find_uncovered_qr_like(
                    path, {"items": []}, detections=retained, decisions=decision
                ),
                ("completed", [[0, 0, 30, 30]]),
            )


    def test_retained_qr_matches_once_and_only_when_unambiguous(self) -> None:
        import cv2
        import numpy as np

        box = [10, 10, 30, 30]
        quad = [[10, 10], [40, 10], [40, 40], [10, 40]]
        detections = [{"id": key, "kind": "qr", "bbox": box} for key in ("a", "b")]
        decisions = [{"finding_id": key, "action": "retain"} for key in ("a", "b")]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(cv2, "QRCodeDetector") as detector:
            path = Path(tmp) / "ambiguous.png"
            Image.new("RGB", (60, 60), "white").save(path)
            for shapes, keep in (([quad, quad], decisions[:1]), ([quad], decisions)):
                detector.return_value.detectMulti.return_value = (True, np.array(shapes))
                self.assertEqual(service._find_uncovered_qr_like(
                    path, {"items": []}, detections=detections, decisions=keep,
                ), ("completed", [box]))


class ServiceAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        service.SESSION.clear()

    def tearDown(self) -> None:
        service.SESSION.clear()

    def test_non_finite_manual_box_is_rejected(self) -> None:
        for value in ("nan", "inf", "-inf"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                service._clamp_manual_box({"bbox": [0, 0, value, 10]}, 100, 100)

    def test_manual_box_uses_actual_intersection_with_image(self) -> None:
        with self.assertRaisesRegex(ValueError, "完全落在图外"):
            service._clamp_manual_box({"bbox": [-1500, 10, 100, 20]}, 1000, 800)
        with self.assertRaisesRegex(ValueError, "完全落在图外"):
            service._clamp_manual_box({"bbox": [1100, 10, 100, 20]}, 1000, 800)
        self.assertEqual(
            service._clamp_manual_box({"bbox": [950, 10, 200, 20]}, 1000, 800)[0],
            [950, 10, 50, 20],
        )
        with self.assertRaisesRegex(ValueError, "太小"):
            service._clamp_manual_box({"bbox": [0, 0, 2, 20]}, 1000, 800)

    def test_lru_eviction_removes_output_and_upload_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            uploads = root / "uploads"
            outputs = root / "outputs"
            uploads.mkdir()
            run_dir = outputs / "run-old"
            run_dir.mkdir(parents=True)
            upload = uploads / ("a" * 32 + ".jpg")
            upload.write_bytes(b"private")
            output = run_dir / "result.jpg"
            output.write_bytes(b"result")
            session = service.Session(max_analyses=1)
            first = service.Analysis(
                id="old",
                source_id="upload:" + "a" * 32,
                path=upload,
                descriptor={},
                detections=(),
                timings={},
                warnings=(),
            )
            second = service.Analysis(
                id="new",
                source_id="sample:new",
                path=Path("unused.jpg"),
                descriptor={},
                detections=(),
                timings={},
                warnings=(),
            )
            with (
                mock.patch.object(service, "UPLOADS", uploads),
                mock.patch.object(service, "OUTPUTS", outputs),
            ):
                session.add(first)
                session.set_output(first.id, output)
                session.add(second)
            self.assertFalse(upload.exists())
            self.assertFalse(run_dir.exists())

    def test_warmup_failure_is_recorded_without_exception_text(self) -> None:
        with mock.patch.object(
            service,
            "analyze_a",
            side_effect=RuntimeError("private value " + "138" + "0013" + "8000"),
        ):
            service.warm_up()
        self.assertFalse(service.SESSION.warm)
        self.assertEqual(service.SESSION.warm_warning, "预热失败：RuntimeError")
        self.assertNotIn("138" + "0013" + "8000", service.status()["warm_warning"])

    def test_server_allocates_revision_from_decision_fingerprint(self) -> None:
        analysis = service.Analysis(
            id="analysis-rev",
            source_id="sample:rev",
            path=Path("unused.jpg"),
            descriptor={},
            detections=(),
            timings={},
            warnings=(),
        )
        service.SESSION.add(analysis)
        self.assertEqual(service.SESSION.allocate_revision("analysis-rev", "first"), 1)
        self.assertEqual(service.SESSION.allocate_revision("analysis-rev", "first"), 1)
        self.assertEqual(service.SESSION.allocate_revision("analysis-rev", "second"), 2)

        with self.assertRaisesRegex(RuntimeError, "不一致"):
            service.SESSION.accept_revision("analysis-rev", 2, "other")
        service.SESSION.accept_revision("analysis-rev", 3, "third")
        self.assertEqual(service.SESSION.allocate_revision("analysis-rev", "third"), 3)

    def test_cleanup_only_removes_current_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(service, "UPLOADS", Path(tmp)):
            source = Path(tmp) / "copy.jpg"
            source.touch()
            original = Path(tmp) / "original.jpg"
            original.touch()
            service.SESSION.add(service.Analysis("one", "upload:one", source, {}, (), {}, ()))
            self.assertTrue(service.cleanup_analysis("one")["cleared"])
            self.assertFalse(source.exists())
            self.assertTrue(original.exists())
            self.assertFalse(service.cleanup_analysis("one")["cleared"])

    def test_analysis_ids_isolate_processing_and_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outputs = root / "outputs"
            outputs.mkdir()

            def resolve(source_id: str) -> Path:
                return root / f"{source_id.rsplit(':', 1)[1]}.jpg"

            def analyze(image: object, image_id: str) -> SimpleNamespace:
                return SimpleNamespace(detections=[], timings_ms={}, warnings=[])

            ingest_calls: list[dict[str, object]] = []

            def export(ingested: object, plan: dict, **kwargs: object) -> SimpleNamespace:
                output = Path(kwargs["output_dir"]) / f"{plan.get('image_id', 'image')}.jpg"
                output.write_bytes(b"generated")
                return SimpleNamespace(
                    metadata_verified_sha256=hashlib.sha256(b"generated").hexdigest(),
                    export=SimpleNamespace(
                        output_path=str(output), output_sha256=hashlib.sha256(b"generated").hexdigest(),
                        source_sha256="source",
                        source_format="JPEG", pixel_mean_abs_diff=0,
                    ),
                    verification={"disposal_state": "not_applicable", "checks": [], "residuals": [],
                                  "image_id": plan["image_id"], "plan_revision": plan["revision"]},
                    full_recheck={"detections": [], "warnings": [], "retained_count": 0,
                                  "unplanned": [], "unplanned_count": 0, "image_id": plan["image_id"]},
                )

            with (
                mock.patch.object(service, "OUTPUTS", outputs),
                mock.patch.object(service, "resolve_source", side_effect=resolve),
                mock.patch.object(service, "_EXIFTOOL", Path("mock-tool")),
                mock.patch.object(service, "_find_uncovered_qr_like", return_value=("completed", [])),
                mock.patch.object(
                    service,
                    "ingest_image",
                    side_effect=lambda path, **kwargs: (
                        ingest_calls.append(kwargs) or FakeIngested(path)
                    ),
                ),
                mock.patch.object(service, "analyze_a", side_effect=analyze),
                mock.patch.object(
                    service,
                    "build_redaction_plan",
                    side_effect=lambda image, *a, **k: {
                        "items": [],
                        "image_id": image["image_id"],
                        "revision": k["revision"],
                    },
                ),
                mock.patch.object(service, "process_and_export", side_effect=export),
            ):
                first = service.detect("sample:first")
                second = service.detect("sample:second")
                self.assertNotEqual(first["analysis_id"], second["analysis_id"])
                report = service.process(
                    "sample:first", [], analysis_id=first["analysis_id"], revision=3
                )
                self.assertEqual(report["analysis_id"], first["analysis_id"])
                self.assertEqual(report["plan_revision"], 3)
                self.assertEqual(report["plan_regions"], [])
                self.assertIn(f"analysis={first['analysis_id']}", report["output_url"])
                self.assertEqual(
                    service.output_image(first["analysis_id"]).name,
                    "image-first.jpg",
                )
                self.assertTrue(ingest_calls)
                self.assertTrue(
                    all(call.get("exiftool_path") == service._EXIFTOOL for call in ingest_calls)
                )
                first_output = service.output_image(first["analysis_id"])
                superseded = service.process(
                    "sample:first", [], analysis_id=first["analysis_id"], revision=4
                )
                self.assertEqual(superseded["plan_revision"], 4)
                self.assertFalse(first_output.parent.exists())
                with self.assertRaises(FileNotFoundError):
                    service.output_image(second["analysis_id"])
                with self.assertRaisesRegex(RuntimeError, "计划版本已过期"):
                    service.process(
                        "sample:first", [], analysis_id=first["analysis_id"], revision=2
                    )


if __name__ == "__main__":
    unittest.main()
