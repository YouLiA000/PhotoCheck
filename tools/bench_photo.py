"""Local synthetic ingest/export and ZIP probes. No user photos or detector timings."""

from __future__ import annotations

import ctypes
import hashlib
import json
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from zipfile import ZipFile

from PIL import Image


def peak_mib() -> float:
    if sys.platform == "win32":
        class Counters(ctypes.Structure):
            _fields_ = [
                ("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32),
                ("peak", ctypes.c_size_t), ("remaining", ctypes.c_size_t * 7),
            ]

        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if not ctypes.windll.psapi.GetProcessMemoryInfo(
            ctypes.c_void_p(-1), ctypes.byref(counters), counters.cb
        ):
            raise ctypes.WinError()
        return counters.peak / 2**20
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == "darwin" else 1024)


def digest(stream):
    return hashlib.file_digest(stream, "sha256").hexdigest()


def run(case: str, root: Path, work: Path) -> tuple[float, float]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from app import service

    if case == "manual":
        start = time.perf_counter()
        with service.ingest_image(root / "manual.png", exiftool_path=service._EXIFTOOL) as source:
            plan = service.build_redaction_plan(
                source.descriptor, [], [], revision=1,
                manual_regions=[{"id": "manual-001", "bbox": [100, 100, 3800, 2800],
                                 "method": "solid"}],
            )
            # Isolate pixel work and both metadata checks. The app still runs full recheck.
            result = service.process_and_export(
                source, plan, output_dir=work, exiftool_path=service._EXIFTOOL,
                run_full_recheck=False,
            )
        elapsed, peak = time.perf_counter() - start, peak_mib()
        assert result.verification["checks"][0]["status"] == "not_applicable"
        assert result.metadata_verified_sha256 == result.export.output_sha256
        with Image.open(result.export.output_path) as saved:
            assert saved.getpixel((2000, 1500)) == (0, 0, 0, 255)
            assert saved.getpixel((0, 0)) == (10, 60, 90, 127)
        return elapsed, peak

    items = []
    session = service.SESSION
    for i in range(3):
        key = str(i)
        path = root / f"{key}.png"
        with path.open("rb") as f:
            sha = digest(f)
        files = {kind: work / f"{key}.{kind}" for kind in ("json", "txt")}
        for file in files.values():
            file.write_bytes(b"{}")
        session.add(service.Analysis(key, "sample:test", path, {}, (), {}, ()))
        session.accept_revision(key, 1, "test")
        session.set_output(key, path)
        snapshot = service.delivery.Export.capture(
            {"plan_revision": 1, "delivery": {"mode": "ready"}, "export": {"sha256": sha}},
            path, files,
        )
        session.publish(key, snapshot)
        items.append({"analysis_id": key, "revision": 1, "sha256": sha, "export_id": snapshot.id})
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as stream:
        start = time.perf_counter()
        service.write_batch_zip(items, stream)
        elapsed, peak = time.perf_counter() - start, peak_mib()
        with ZipFile(stream) as archive:
            assert archive.namelist() == ["photo-01.png", "photo-02.png", "photo-03.png"]
            for name, item in zip(archive.namelist(), items, strict=True):
                with archive.open(name) as member:
                    assert digest(member) == item["sha256"]
    return elapsed, peak


def benchmark() -> None:
    with tempfile.TemporaryDirectory(prefix="pc-bench-") as tmp:
        root = Path(tmp)
        Image.new("RGBA", (4000, 3000), (10, 60, 90, 127)).save(root / "manual.png")
        rng = random.Random(42)
        for i in range(3):
            raw = rng.randbytes(3000 * 2600 * 3)
            with Image.frombytes("RGB", (3000, 2600), raw) as image:
                image.save(root / f"{i}.png")
            del raw
        for case in ("manual", "zip"):
            samples = []
            for _ in range(4):  # Discard one warm-up. Fresh process per sample for peak RSS.
                output = subprocess.check_output([sys.executable, "-B", __file__, case, tmp])
                samples.append(json.loads(output))
            seconds, peak = map(statistics.median, zip(*samples[1:]))
            print(f"{case}: {seconds:.3f} s, {peak:.1f} MiB peak (median of 3)", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        benchmark()
    elif len(sys.argv) == 3 and sys.argv[1] in {"manual", "zip"}:
        with tempfile.TemporaryDirectory(prefix="pc-run-") as work:
            print(json.dumps(run(sys.argv[1], Path(sys.argv[2]), Path(work))))
    else:
        raise SystemExit("Usage: python tools/bench_photo.py")
