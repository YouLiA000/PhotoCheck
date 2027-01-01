"""Offline acceptance boundaries, using small synthetic archives only."""

from __future__ import annotations

import json
import zipfile

import pytest

from tools import build_app, smoke, verify_package


def package(root, *, missing=None, extra=None, override=None):
    archive = root / "release.zip"
    files = {name: b"x" for name in verify_package.REQUIRED
             if name not in {missing, "BUILD_INFO.json"}}
    if extra:
        files[extra] = b"x"
    manifest = {
        "git_revision": "a" * 40,
        "contract_version": "photocheck/v4",
        "file_count_before_build_info": len(files),
        "bytes_before_build_info": len(files),
        **(override or {}),
    }
    with zipfile.ZipFile(archive, "w") as bundle:
        for name, blob in files.items():
            bundle.writestr("PhotoCheck_App/" + name, blob)
        bundle.writestr("PhotoCheck_App/BUILD_INFO.json", json.dumps(manifest))
    digest = verify_package.sha256(archive)
    archive.with_suffix(".zip.sha256").write_text(f"{digest}  {archive.name}\n", encoding="ascii")
    return archive


def test_verification_reads_only_the_archive_and_checksum(tmp_path):
    archive = package(tmp_path)
    assert verify_package.verify(archive)["git_revision"] == "a" * 40
    assert not (tmp_path / "PhotoCheck_App").exists()
    with pytest.raises(ValueError, match="SHA-256"):
        verify_package.verify(archive, "0" * 64)
    with archive.open("ab") as stream:
        stream.write(b"tampered")
    assert verify_package.main([str(archive)]) == 1


def test_checksum_is_bound_to_archive_name(tmp_path):
    archive = package(tmp_path)
    digest = verify_package.sha256(archive)
    archive.with_suffix(".zip.sha256").write_text(f"{digest}  other.zip\n", encoding="ascii")
    with pytest.raises(ValueError, match="filename"):
        verify_package.verify(archive)
    assert verify_package.main([str(archive), "--sha256", digest]) == 0


@pytest.mark.parametrize("extra", ["../outside", r"app\..\file", "START.bat", "work/outputs/x",
                                   "app/tests/test.py", "LPT1", "dataset/real/file",
                                   "app/cache.pyc", "app/__pycache__/x", "a:b"])
def test_bad_member_rejected_even_with_matching_digest(tmp_path, extra):
    with pytest.raises(ValueError):
        verify_package.verify(package(tmp_path, extra=extra))


@pytest.mark.parametrize("missing", ["docs/功能规格卡_v1.4.md", "runtime/exiftool/exiftool.exe",
                                     "app/delivery.py", "app/metadata_review.py", "app/web/batch.js", "app/web/manual.js",
                                     "app/selfcheck.py", "app/web/app.js", "app/web/review.js", "app/samples/demo-03.jpg"])
def test_incomplete_bundle_fails(tmp_path, missing):
    with pytest.raises(ValueError, match="missing"):
        verify_package.verify(package(tmp_path, missing=missing))


@pytest.mark.parametrize("override", [{"git_revision": "unknown"}, {"contract_version": "old"},
                                      {"file_count_before_build_info": 0},
                                      {"bytes_before_build_info": 1}])
def test_wrong_manifest_fails(tmp_path, override):
    with pytest.raises(ValueError, match="BUILD_INFO"):
        verify_package.verify(package(tmp_path, override=override))


@pytest.mark.parametrize("fail,verify_only", [(True, False), (False, False), (False, True)])
def test_build_publishes_only_after_extraction_and_preserves_previous_data(
        tmp_path, monkeypatch, fail, verify_only):
    previous = tmp_path / "PhotoCheck_App" / "work" / "existing.txt"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"keep")
    monkeypatch.setattr(build_app, "DIST", tmp_path)
    monkeypatch.setattr(build_app, "_preflight", lambda: None)

    def assemble(out):
        out.mkdir(parents=True)
        (out / "test").touch()

    def probe(out):
        assert "解压 验收" in out.parts
        assert (out / "test").is_file()
        assert not list(tmp_path.glob("PhotoCheck_App_win64_*"))
        if fail:
            raise RuntimeError("bad download")

    monkeypatch.setattr(build_app, "_assemble", assemble)
    monkeypatch.setattr(verify_package, "verify", lambda path: {"worktree_dirty": False})
    monkeypatch.setattr(build_app, "_audit_build_tree", probe)
    if fail:
        with pytest.raises(RuntimeError, match="bad download"):
            build_app.build()
    else:
        result = build_app.build(verify_only=verify_only)
        if not verify_only:
            assert (result / "test").exists()
            assert len(list(result.parent.glob("*.zip.sha256"))) == 1
    assert not list(tmp_path.glob(".build-*"))
    assert bool(list(tmp_path.glob("PhotoCheck_App_win64_*"))) == (not fail and not verify_only)
    assert previous.read_bytes() == b"keep"


def test_default_runs_distinct_groups_without_sealed_tests_or_audit(tmp_path, monkeypatch):
    daily = dict(smoke.steps(tmp_path, sealed=False, quick=False))
    assert {"vendor", "environment", "core", "detectors", "tools", "app", "samples", "dev-eval"} <= daily.keys()
    assert "seal" not in daily and "--check" in daily["vendor"]
    assert all(arg in daily["tools"] for arg in smoke.DEV_ONLY)
    assert "app/tests" not in daily["core"] and "-I" in daily["samples"]
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    assert "PYTEST_ADDOPTS" not in smoke._env()
    monkeypatch.setattr(smoke, "_run", lambda cmd: (0, "1 passed" if "pytest" in cmd else "# pass 7"))
    monkeypatch.setattr(smoke, "_audit_c_only", lambda: pytest.fail("unexpected audit"))
    assert smoke.main([]) == 0
    assert set(dict(smoke.steps(tmp_path, sealed=False, quick=True))) == {"vendor", "environment", "samples"}


def test_no_test_execution_is_a_failure_without_raw_log_replay(monkeypatch, capsys):
    monkeypatch.setattr(smoke, "_run", lambda cmd: (0, "private-diagnostic\n2 skipped"))
    assert smoke.main([]) == 1
    output = capsys.readouterr().out
    assert "private-diagnostic" not in output and "2 skipped" in output
