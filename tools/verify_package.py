"""Check a PhotoCheck ZIP without extracting or executing its contents."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import stat
import zipfile
from pathlib import Path, PureWindowsPath

REQUIRED = (
    "启动.bat", "Start.bat", "自检.bat", "Check.bat", "README_FIRST.txt",
    "使用说明.txt", "项目说明.md", "README.md", "requirements.txt",
    "app/main.py", "app/server.py", "app/selfcheck.py", "app/service.py",
    "app/delivery.py", "app/metadata_review.py", "app/web/batch.js", "app/web/manual.js",
    "app/web/index.html", "app/web/app.js", "app/web/review.js", "app/web/style.css", "app/samples/samples.json",
    "app/samples/demo-02.jpg", "app/samples/demo-03.jpg",
    "app/vendor/photocheck/core/export.py",
    "runtime/python.exe", "runtime/python311.dll", "runtime/msvcr120.dll",
    "runtime/exiftool/exiftool.exe", "docs/功能规格卡_v1.4.md", "BUILD_INFO.json",
)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _member(entry: zipfile.ZipInfo) -> str:
    root, *parts = entry.orig_filename.split("/")
    if (root != "PhotoCheck_App" or not parts
            or any(not p or p.endswith((".", " ")) or PureWindowsPath(p).is_reserved()
                   or re.search(r'[\\:*?"<>|\x00-\x1f]', p) for p in parts)
            or stat.S_ISLNK(entry.external_attr >> 16)):
        raise ValueError("Invalid portable ZIP path")
    name = "/".join(parts)
    folded = name.casefold().split("/")
    if (folded[0] in {"work", "dataset", "results", ".git"}
            or {"__pycache__", ".pytest_cache"} & set(folded)
            or folded[-1].endswith((".pyc", ".pyo"))
            or (folded[0] == "app" and {"tests", "tests_integration"} & set(folded))):
        raise ValueError("Unexpected runtime or development files in ZIP")
    return name


def verify(archive: Path, expected: str | None = None) -> dict:
    if expected is None:
        sidecar = archive.with_suffix(".zip.sha256").read_text(encoding="ascii")
        expected, _, name = sidecar.strip().partition("  ")
        if name != archive.name:
            raise ValueError("Checksum filename mismatch")
    if not re.fullmatch("[0-9a-fA-F]{64}", expected) or sha256(archive) != expected.lower():
        raise ValueError("SHA-256 mismatch")
    with zipfile.ZipFile(archive) as bundle:
        entries = bundle.infolist()
        files = {_member(e): e for e in entries}
        if len({k.casefold() for k in files}) != len(entries):
            raise ValueError("Ambiguous ZIP filenames")
        if any(key not in files or not files[key].file_size for key in REQUIRED):
            raise ValueError("Required portable file missing or empty")
        manifest = files["BUILD_INFO.json"]
        if manifest.file_size > 65536:
            raise ValueError("Invalid BUILD_INFO size")
        info = json.loads(bundle.read(manifest))
        if (not isinstance(info, dict) or info.get("contract_version") != "photocheck/v4"
                or not isinstance(info.get("git_revision"), str)
                or not re.fullmatch(r"[0-9a-f]{40}", info["git_revision"])
                or info.get("file_count_before_build_info") != len(files) - 1
                or info.get("bytes_before_build_info")
                != sum(e.file_size for e in entries) - manifest.file_size):
            raise ValueError("BUILD_INFO mismatch")
        if bundle.testzip() is not None:
            raise ValueError("ZIP integrity check failed")
        return info


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--sha256", help="Trusted release digest (default: adjacent .zip.sha256)")
    args = parser.parse_args(argv)
    try:
        info = verify(args.archive, args.sha256)
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile):
        print("[FAIL] Check the ZIP, SHA-256, required files and BUILD_INFO.")
        return 1
    print("[OK] SHA-256, contents and BUILD_INFO match. Build:", info["git_revision"])
    if info.get("worktree_dirty"):
        print("[WARN] This local build includes uncommitted changes.")
    print("Verify the digest against a trusted release before running any code.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
