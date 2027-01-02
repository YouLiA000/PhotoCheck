"""Offline Windows workflow benchmark. Run each scenario in a fresh process."""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import sys
import tempfile
import time
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from app import service  # noqa: E402
from app.tests.test_care_export import care_page  # noqa: E402
from photocheck.network_guard import OfflineGuard  # noqa: E402


def peak_mib() -> float:
    """Windows PROCESS_MEMORY_COUNTERS, including the model warm-up."""
    class Counters(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                    ("peak", ctypes.c_size_t), ("rest", ctypes.c_size_t * 7)]

    stats = Counters()
    stats.size = ctypes.sizeof(stats)
    if not ctypes.windll.psapi.GetProcessMemoryInfo(
        ctypes.c_void_p(-1), ctypes.byref(stats), stats.size
    ):
        raise ctypes.WinError()
    return round(stats.peak / 1024**2, 1)


def fixture(index: int, large: bool) -> bytes:
    image, _, _ = care_page(f"BX{71289346 + index}")
    data = BytesIO()
    with image:
        if large:
            with image.resize((4350, 2790), Image.Resampling.BICUBIC) as enlarged:
                enlarged.save(data, "PNG")
        else:
            image.save(data, "PNG")
    return data.getvalue()


def measure(large: bool, root: Path) -> dict:
    service.UPLOADS, service.OUTPUTS = root / "uploads", root / "outputs"
    service.UPLOADS.mkdir()
    service.OUTPUTS.mkdir()
    service.SESSION = service.Session()
    service.warm_up()
    if not service.SESSION.warm:
        raise RuntimeError("model warm-up failed")
    samples = [fixture(i, large) for i in range(1 if large else 8)]
    times = dict(detect=0, export=0, preview=0, zip=0, cleanup=0)
    requests, counts = [], []
    fingerprint = hashlib.sha256()
    for payload in samples:
        start = time.perf_counter()
        a = service.detect_upload(payload)
        times["detect"] += time.perf_counter() - start
        selected = [d["id"] for d in a["detections"] if d.get("bbox")]
        if not selected or a["warnings"]:
            raise RuntimeError("incomplete detection")
        start = time.perf_counter()
        report = service.process(a["source_id"], selected, analysis_id=a["analysis_id"], method="solid")
        times["export"] += time.perf_counter() - start
        if (report["warnings"] or not report["full_recheck"] or report["qr_probe_status"] != "completed"
                or len(report["checks"]) != len(selected) or report["delivery"]["mode"] == "blocked"):
            raise RuntimeError("incomplete verification or blocked export")
        counts.append((len(selected), report["region_state"], report["delivery"]["mode"]))
        request = dict(analysis_id=a["analysis_id"], export_id=report["export_id"],
                       revision=report["plan_revision"], sha256=report["export"]["sha256"], confirmed=True)
        requests.append(request)
        start = time.perf_counter()
        _, preview = service.SESSION.read_export(request, "preview")
        times["preview"] += time.perf_counter() - start
        with Image.open(BytesIO(preview)) as check:
            check.verify()
        del preview
        if hashlib.sha256(payload).hexdigest() != report["export"]["source_sha256"]:
            raise RuntimeError("unexpected source change")
    with tempfile.TemporaryFile(dir=root) as stream:
        start = time.perf_counter()
        service.write_batch_zip(requests, stream)
        times["zip"] += time.perf_counter() - start
        with ZipFile(stream) as archive:
            for entry, request in zip(archive.infolist(), requests, strict=True):
                with archive.open(entry) as member:
                    digest = hashlib.file_digest(member, "sha256").hexdigest()
                if digest != request["sha256"]:
                    raise RuntimeError("ZIP mismatch")
                # ICC creation time may differ across processes. Compare decoded
                # samples independently from each individual ZIP integrity check.
                with archive.open(entry) as member, Image.open(member) as image:
                    fingerprint.update(f"{image.size}/{image.mode}".encode("ascii"))
                    for top in range(0, image.height, 128):
                        with image.crop((0, top, image.width, min(image.height, top + 128))) as tile:
                            fingerprint.update(tile.tobytes())
    start = time.perf_counter()
    for request in requests:
        if not service.cleanup_analysis(request["analysis_id"])["cleared"]:
            raise RuntimeError("cleanup failed")
    times["cleanup"] += time.perf_counter() - start
    if any(service.UPLOADS.iterdir()) or any(service.OUTPUTS.iterdir()):
        raise RuntimeError("residual files")
    return dict(seconds={k: round(v, 3) for k, v in times.items()}, total_s=round(sum(times.values()), 3),
                peak_mib=peak_mib(), checks=counts, pixel_digest=fingerprint.hexdigest())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=["large", "batch"])
    args = parser.parse_args()
    with OfflineGuard(), tempfile.TemporaryDirectory(prefix="pc-bench-") as temp:
        print(json.dumps(measure(args.scenario == "large", Path(temp))))
