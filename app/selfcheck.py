"""Offline diagnostics for the portable runtime and its built-in samples."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "app" / "vendor"
EXPECTED_EXIFTOOL = "13.61"
# Positive controls for this package, never acceptance rules for user photos.
SAMPLES = {
    "demo-02": {"qr_wifi", "qr_vcard", "phone"},
    "demo-03": {"gps", "datetime", "device", "software", "phone", "idcard"},
}


class CheckFailure(RuntimeError):
    """Only fixed, non-sensitive troubleshooting messages are shown."""


def require(condition, message: str) -> None:
    if not condition:
        raise CheckFailure(message)


def barcode_probe():
    """Synthetic Code 128, set C, pairs 01..08, modulo-103 check digit 0."""
    from PIL import Image, ImageDraw

    widths = ("211232", "222122", "222221", "121223", "121322", "131222",
              "122213", "122312", "132212", "212222", "2331112")
    image = Image.new("RGB", (453, 136), "white")
    draw = ImageDraw.Draw(image)
    x = 42
    for index, width in enumerate("".join(widths)):
        end = x + 3 * int(width)
        if index % 2 == 0:
            draw.rectangle((x, 18, end - 1, 117), fill="black")
        x = end
    return image


def check_barcode() -> None:
    from photocheck.detectors.a_engine.core.detect.qr import detect_qr

    expected = "".join(f"{i:02d}" for i in range(1, 9))
    require(any(h.symbology == "CODE128" and h.payload == expected
                for h in detect_qr(barcode_probe())), "Code 128 decoding failed.")
    print("[OK] Code 128 decode")


def check_runtime(service) -> None:
    if service.WORK.resolve() != (ROOT / "work").resolve():
        print("[WARN] work/ is not writable. Using system temp. Extract to a writable folder.")
    detectors = service.status()["detectors"]
    for key in ("ocr", "qr", "face"):
        require(detectors.get(key) == "ok", f"{key} detector unavailable. Check models and DLLs.")
        print(f"[OK] {key} detector")
    require(detectors.get("qr_backend") == "pyzbar",
            "Barcode support degraded. Check pyzbar and MSVCR120.dll.")
    check_barcode()
    tool = service.exiftool_path()
    require(tool and tool.is_file(), "ExifTool missing. Restore the complete exiftool folder.")
    try:
        result = subprocess.run([str(tool), "-ver"], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        raise CheckFailure("Cannot run ExifTool. Check permissions and extraction.") from None
    require(result.returncode == 0 and result.stdout.strip() == EXPECTED_EXIFTOOL.encode(),
            f"ExifTool failed or wrong version. Restore ExifTool {EXPECTED_EXIFTOOL}.")
    print(f"[OK] ExifTool {EXPECTED_EXIFTOOL}")
    require(SAMPLES.keys() <= {row["id"] for row in service.samples()},
            "Missing built-in samples. Extract the entire ZIP.")


def check_report(report, image_id, selected) -> None:
    require(report["disposal_state"] == "passed" and report["plan_revision"] == 1
            and report.get("region_state") == "passed"
            and report.get("delivery") == {"mode": "ready", "reasons": []}
            and report["exiftool"] is True and report["warnings"] == []
            and report["residuals"] == [] and report["undecoded_qr"] == []
            and report.get("qr_probe_status") == "completed",
            "Sample verification incomplete or residual found.")
    regions, checks = report["plan_regions"], report["checks"]
    ids = {r["id"] for r in regions}
    require(selected and len(ids) == len(regions) == len(selected) == report["plan_items"]
            and {r["finding_id"] for r in regions} == set(selected)
            and all(r["method"] == "solid" for r in regions)
            and report["decisions"] == {"redact": len(selected), "retain": 0},
            "Sample redaction plan incomplete.")
    require(len(checks) == len(ids) and {c["region_id"] for c in checks} == ids
            and all(c["status"] == "passed" for c in checks),
            "Sample region checks missing or unsuccessful.")
    scan = report["full_recheck"]
    require(scan and scan["image_id"] == image_id and scan["warnings"] == []
            and scan["retained_count"] == scan["unplanned_count"] == 0
            and scan["detections"] == scan["unplanned"] == [],
            "Sample full-image recheck incomplete or unexpected findings.")


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def check_metadata(output, tool):
    from photocheck.core import clear_metadata_cache, metadata_residual_tags, read_metadata

    clear_metadata_cache()
    metadata = read_metadata(output, exiftool_path=tool)
    require(not metadata_residual_tags(metadata), "Metadata remains in the sample export.")


def check_sample(service, name: str) -> None:
    from PIL import Image

    source = f"sample:{name}"
    original = service.resolve_source(source)
    before = digest(original)
    detected = service.detect(source)
    key = detected["analysis_id"]
    output = None
    try:
        items = detected["detections"]
        require(not detected["warnings"] and SAMPLES[name] <= {d["subtype"] for d in items},
                "Expected sample findings missing or detector warnings present.")
        selected = [d["id"] for d in items if d["kind"] != "meta"]
        report = service.process(source, selected, method="solid", analysis_id=key, revision=1)
        output = service.output_image(key)
        check_report(report, detected["image_id"], selected)
        before_tags = detected.get("source_metadata")
        expected = {"gps", "datetime", "device", "software"} if name == "demo-03" else set()
        require(isinstance(before_tags, list) and {r["id"] for r in before_tags} == expected
                and report.get("metadata") == {"source": before_tags, "status": "verified", "output": []},
                "Sample metadata comparison missing or inconsistent.")
        saved = json.loads(service.report_file("json", key).read_text(encoding="utf-8"))
        fields = ("export", "plan_revision", "plan_regions", "plan_items", "decisions",
                  "disposal_state", "checks", "residuals", "full_recheck", "warnings",
                  "undecoded_qr", "exiftool", "region_state", "delivery", "metadata")
        require(not {"analysis_id", "output_path", "output_url", "reports", "export_id"}.intersection(saved)
                and all(saved[k] == report[k] for k in fields)
                and saved.get("qr_probe_status") == report.get("qr_probe_status")
                and saved["image"]["image_id"] == detected["image_id"]
                and service.report_file("txt", key).read_text(encoding="utf-8").strip(),
                "Sample reports missing, stale or inconsistent.")
        export = saved["export"]
        require(before == digest(original) == export["source_sha256"]
                and before != digest(output) == export["sha256"]
                and output.name == export["name"], "Sample file hash mismatch.")
        with Image.open(output) as image:
            image.load()
            require(image.size == (detected["width"], detected["height"]),
                    "Sample export dimensions changed.")
        check_metadata(output, service.exiftool_path())
    finally:
        cleared = service.cleanup_analysis(key)
        if output is not None:
            require(cleared.get("cleared") and not output.parent.exists(),
                    "Sample cleanup failed. Close files and retry.")
    print(f"[OK] {name} detection, export, reports, recheck and cleanup")


def run(service) -> None:
    check_runtime(service)
    # Keep diagnostics separate from live sessions, even after a partial write.
    previous = service.OUTPUTS
    try:
        with tempfile.TemporaryDirectory(dir=previous, prefix="check-") as temporary:
            service.OUTPUTS = Path(temporary)
            for name in SAMPLES:
                check_sample(service, name)
            require(not any(service.OUTPUTS.iterdir()), "Sample cleanup incomplete.")
    finally:
        service.OUTPUTS = previous


def main() -> int:
    print("PhotoCheck offline self-check")
    if sys.version_info[:2] != (3, 11) or struct.calcsize("P") != 8:
        print("[FAIL] Python 3.11 64-bit required. Use the bundled runtime.")
        return 1
    previous_path = sys.path[:]
    sys.path[:0] = [str(VENDOR), str(ROOT)]
    try:
        from photocheck.network_guard import OfflineGuard, assert_network_blocked

        with OfflineGuard():
            assert_network_blocked()
            for module in ("numpy", "cv2", "onnxruntime", "rapidocr_onnxruntime", "PIL",
                           "pyzbar.pyzbar", "jsonschema", "piexif"):
                try:
                    __import__(module)
                except Exception:
                    raise CheckFailure(f"Cannot import {module}. Check dependencies and DLLs.") from None
            from app import service

            run(service)
    except CheckFailure as exc:
        print(f"[FAIL] {exc}")
    except PermissionError:
        print("[FAIL] Access denied. Close open files and use a writable folder.")
    except Exception as exc:
        print(f"[FAIL] Check runtime, samples and reports ({type(exc).__name__}).")
    else:
        print("[OK] Built-in checks passed. This does not certify other images.")
        return 0
    finally:
        sys.path[:] = previous_path
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
