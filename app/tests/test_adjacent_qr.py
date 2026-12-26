"""相邻双二维码的独立保留/遮盖回归（真实检测、合框、导出、重扫与 ZIP）。"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import qrcode
from PIL import Image

from app import service


def _make_adjacent_qr_png() -> tuple[bytes, tuple[int, int]]:
    """复现评审用例：两张 264×264 合成码，白边保留，间隔 24px 贴在 568×304 白底上。"""
    left = qrcode.make("https://example.edu/adjacent-left", version=2, box_size=8, border=4)
    right = qrcode.make("https://example.edu/adjacent-right", version=2, box_size=8, border=4)
    canvas = Image.new("RGB", (568, 304), "white")
    canvas.paste(left, (20, 20))
    canvas.paste(right, (284, 20))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue(), left.size


class AdjacentQrDecisions(unittest.TestCase):
    def test_four_decision_combinations_keep_codes_independent(self):
        payload, qr_size = _make_adjacent_qr_png()
        source = np.array(Image.open(io.BytesIO(payload)).convert("RGB"))
        # 两个取样窗口完全落在各自码图内部（避开外扩边界与白边接缝）。
        left_slice = (slice(60, 240), slice(60, 240))
        right_slice = (slice(60, 240), slice(324, 504))
        self.assertGreater(qr_size[0], 240)

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = service.Session(max_analyses=8)
        self.enterContext(patch.object(service, "SESSION", session))
        self.enterContext(patch.object(service, "UPLOADS", root / "uploads"))
        self.enterContext(patch.object(service, "OUTPUTS", root / "outputs"))
        service.UPLOADS.mkdir()
        service.OUTPUTS.mkdir()

        source_id = service.save_upload("adjacent.png", payload)
        detected = service.detect(source_id)
        qr_ids = [d["id"] for d in detected["detections"] if d["kind"] == "qr"]
        self.assertEqual(len(qr_ids), 2, "应分别检出两枚相邻二维码")
        analysis_id = detected["analysis_id"]

        cases = [
            ("all-retain", [], "not_applicable", {"redact": 0, "retain": 2}, 0, 2, (False, False)),
            ("redact-left", qr_ids[:1], "passed", {"redact": 1, "retain": 1}, 1, 1, (True, False)),
            ("redact-right", qr_ids[1:], "passed", {"redact": 1, "retain": 1}, 1, 1, (False, True)),
            ("redact-both", qr_ids, "passed", {"redact": 2, "retain": 0}, 2, 0, (True, True)),
        ]
        for name, selected, expected_state, decisions, item_count, retained_count, black in cases:
            with self.subTest(case=name):
                result = service.process(source_id, selected, analysis_id=analysis_id)
                recheck = result["full_recheck"]
                self.assertEqual(result["disposal_state"], expected_state)
                self.assertEqual(result["delivery"]["mode"], "confirm" if retained_count else "ready")
                self.assertEqual(result["decisions"], decisions)
                self.assertEqual(result["plan_items"], item_count)
                self.assertEqual(result["qr_probe_status"], "completed")
                self.assertEqual(result["undecoded_qr"], [])
                self.assertEqual(recheck["retained_count"], retained_count)
                self.assertEqual(recheck["unplanned_count"], 0)
                self.assertEqual(
                    len([r for r in result["residuals"] if r["reason"] == "retained"]),
                    decisions["retain"],
                )
                # 每个计划框只覆盖对应的一枚码，绝不能横跨两枚（合并后宽约 531）。
                for region in result["plan_regions"]:
                    _, _, w, _ = region["bbox"]
                    self.assertLess(w, 280)
                if item_count == 2:
                    self.assertNotEqual(
                        result["plan_regions"][0]["bbox"], result["plan_regions"][1]["bbox"]
                    )

                stream = io.BytesIO()
                service.write_batch_zip(
                    [{
                        "analysis_id": analysis_id,
                        "export_id": result["export_id"],
                        "confirmed": True,
                        "revision": result["plan_revision"],
                        "sha256": result["export"]["sha256"],
                    }],
                    stream,
                )
                with zipfile.ZipFile(io.BytesIO(stream.getvalue())) as archive:
                    exported = np.array(
                        Image.open(io.BytesIO(archive.read(archive.namelist()[0]))).convert("RGB")
                    )
                for window, should_be_black, original in zip(
                    (left_slice, right_slice), black, (source[left_slice], source[right_slice])
                ):
                    if should_be_black:
                        self.assertTrue((exported[window] == 0).all(), f"{name}: 选中码区必须全黑")
                    else:
                        self.assertTrue(
                            (exported[window] == original).all(), f"{name}: 未选中码区像素必须不变"
                        )

    def test_unplanned_qr_is_still_blocked_on_adjacent_layout(self):
        """修复不能变成「忽略所有码形」：计划外二维码仍须判 failed 并禁止打包。"""
        payload, _ = _make_adjacent_qr_png()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        session = service.Session(max_analyses=8)
        self.enterContext(patch.object(service, "SESSION", session))
        self.enterContext(patch.object(service, "UPLOADS", root / "uploads"))
        self.enterContext(patch.object(service, "OUTPUTS", root / "outputs"))
        service.UPLOADS.mkdir()
        service.OUTPUTS.mkdir()

        source_id = service.save_upload("adjacent.png", payload)
        detected = service.detect(source_id)
        analysis_id = detected["analysis_id"]
        result = service.process(source_id, [], analysis_id=analysis_id)
        self.assertEqual(result["disposal_state"], "not_applicable")

        # 在导出图下方空白处补一枚未参与任何 Decision 的二维码，模拟计划外/漏遮码。
        output = Path(result["output_path"])
        with Image.open(output) as image:
            base = image.convert("RGB")
            canvas = Image.new("RGB", (base.width, base.height + 180), "white")
            canvas.paste(base, (0, 0))
        canvas.paste(
            qrcode.make("https://example.edu/unplanned", version=1, box_size=4, border=4),
            (20, base.height + 20),
        )
        canvas.save(output, format="PNG")
        status, boxes = service._find_uncovered_qr_like(
            output,
            {"items": []},
            detections=detected["detections"],
            decisions=[{"finding_id": d["id"], "action": "retain"} for d in detected["detections"]],
        )
        self.assertEqual(status, "completed")
        self.assertTrue(boxes)
        report = json.loads(session.report("json", analysis_id).read_text(encoding="utf-8"))
        report["qr_probe_status"] = status
        report["undecoded_qr"] = boxes
        report.update(service.delivery.decide(report, detected["image_id"], {
            "image_id": detected["image_id"], "plan_revision": result["plan_revision"],
        }))
        self.assertEqual(report["delivery"]["mode"], "blocked")
        self.assertEqual(report["disposal_state"], "failed")
        session.report("json", analysis_id).write_text(
            json.dumps(report, ensure_ascii=False), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            service.write_batch_zip(
                [{
                    "analysis_id": analysis_id,
                    "export_id": result["export_id"],
                    "confirmed": True,
                    "revision": result["plan_revision"],
                    "sha256": result["export"]["sha256"],
                }],
                io.BytesIO(),
            )


if __name__ == "__main__":
    unittest.main()
