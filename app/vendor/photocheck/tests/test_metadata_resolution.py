from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from photocheck.core import metadata


class ExifToolResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        metadata.clear_metadata_cache()

    def tearDown(self) -> None:
        metadata.clear_metadata_cache()

    def test_bundled_runtime_is_used_when_path_and_environment_are_absent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runtime_python = root / "runtime" / "python.exe"
            runtime_python.parent.mkdir()
            runtime_python.write_bytes(b"")
            bundled = root / "runtime" / "exiftool" / "exiftool.exe"
            bundled.parent.mkdir()
            bundled.write_bytes(b"")

            env = {key: value for key, value in os.environ.items() if key != "PHOTOCHECK_EXIFTOOL"}
            with (
                mock.patch.object(metadata.sys, "executable", str(runtime_python)),
                mock.patch.object(metadata.shutil, "which", return_value=None),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(metadata, "PROJECT_ROOT", root),
            ):
                self.assertEqual(metadata.resolve_exiftool(), bundled.resolve())

    def test_development_tools_directory_is_discovered_from_project_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            bundled = root / "tools" / "exiftool" / "exiftool.exe"
            bundled.parent.mkdir(parents=True)
            bundled.write_bytes(b"")

            env = {key: value for key, value in os.environ.items() if key != "PHOTOCHECK_EXIFTOOL"}
            with (
                mock.patch.object(metadata.sys, "executable", str(root / ".venv" / "Scripts" / "python.exe")),
                mock.patch.object(metadata.shutil, "which", return_value=None),
                mock.patch.dict(os.environ, env, clear=True),
                mock.patch.object(metadata, "PROJECT_ROOT", root),
            ):
                self.assertEqual(metadata.resolve_exiftool(), bundled.resolve())

    def test_invalid_explicit_path_fails_loudly(self) -> None:
        with mock.patch.object(metadata, "resolve_exiftool", wraps=metadata.resolve_exiftool):
            with self.assertRaisesRegex(metadata.MetadataScanError, "explicit path"):
                metadata.resolve_exiftool("Z:\\missing\\exiftool.exe")

    def test_metadata_cache_avoids_repeating_exiftool_for_unchanged_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            image = root / "image.jpg"
            image.write_bytes(b"image")
            executable = root / "exiftool.exe"
            executable.write_bytes(b"tool")
            completed = mock.Mock(returncode=0, stdout=b'[{"File:FileType":"JPEG","EXIF:Model":"x"}]')
            with (
                mock.patch.object(metadata, "resolve_exiftool", return_value=executable),
                mock.patch.object(metadata.subprocess, "run", return_value=completed) as run,
            ):
                first = metadata.read_metadata(image)
                second = metadata.read_metadata(image)
            self.assertEqual(first, {"EXIF:Model": "x"})
            self.assertEqual(second, first)
            self.assertEqual(run.call_count, 1)

    def test_preserved_mtime_does_not_reuse_previous_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "sample.jpg"
            image.write_bytes(b"first")
            before = image.stat()
            with mock.patch.object(metadata.subprocess, "run", side_effect=[
                mock.Mock(returncode=0, stdout=b'[{"File:FileType":"JPEG"}]'),
                mock.Mock(returncode=0, stdout=b'[{"File:FileType":"JPEG","File:Comment":"test"}]'),
            ]) as run:
                self.assertEqual(metadata.read_metadata(image, exiftool_path=image), {})
                image.write_bytes(b"other")
                os.utime(image, ns=(before.st_atime_ns, before.st_mtime_ns))
                observed = metadata.read_metadata(image, exiftool_path=image)
                self.assertEqual(metadata.metadata_residual_tags(observed), ("JPEG:Comment",))
                self.assertEqual(run.call_count, 2)

    def test_bound_scans_are_fresh_and_do_not_store_raw_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "sample.jpg"
            image.write_bytes(b"first")
            digest = hashlib.sha256(b"first").hexdigest()
            result = mock.Mock(returncode=0, stdout=b'[{"File:FileType":"JPEG","IFD0:Model":"test"}]')
            with mock.patch.object(metadata.subprocess, "run", return_value=result) as run:
                for _ in range(2):
                    metadata.read_metadata(image, exiftool_path=image, expected_sha256=digest)
                self.assertEqual(run.call_count, 2)
                self.assertFalse(metadata._METADATA_CACHE)
                with self.assertRaises(metadata.MetadataScanError):
                    metadata.read_metadata(image, exiftool_path=image, expected_sha256="wrong")

    def test_incomplete_scans_never_become_an_empty_success(self):
        for payload in (
            b'[{}]', b'[{"File:FileType":"JPEG","ExifTool:Error":"private-text"}]',
            b'[{"File:FileType":"JPEG","ExifTool:Warning":"private-text"}]',
        ):
            with self.subTest(payload=payload), mock.patch.object(
                metadata.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=payload),
            ):
                with self.assertRaises(metadata.MetadataScanError) as caught:
                    metadata.read_metadata(__file__, exiftool_path=__file__)
                self.assertNotIn("private-text", str(caught.exception))
