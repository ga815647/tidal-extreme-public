"""離線測試。只使用暫存目錄和合成資料。"""

from hashlib import sha256
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).with_name("build_public.py")
build = runpy.run_path(str(SCRIPT))


class PublicBuildTests(unittest.TestCase):
    def test_check_nested_beta_hash_before_opening_tar(self):
        blob = b"not a gzip archive"
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as outer:
            entry = tarfile.TarInfo("kit/public/example.tar.gz")
            entry.size = len(blob)
            outer.addfile(entry, io.BytesIO(blob))
        stream.seek(0)
        with tarfile.open(fileobj=stream) as outer:
            with self.assertRaisesRegex(ValueError, "example SHA-256"):
                build["beta_files"](outer, "example", "0" * 64, "root", set())

    def test_check_beta_hash_before_opening_tar(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            asset = path / "bad.tar"
            asset.write_bytes(b"not a tar")
            result = subprocess.run(
                [sys.executable, "-IB", SCRIPT, asset, path / "kit"],
                cwd=path, capture_output=True, text=True,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Beta 1 SHA-256", result.stderr)
            self.assertFalse((path / "kit").exists())

    def test_existing_kit_is_preserved(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "marker").touch()
            result = subprocess.run(
                [sys.executable, "-IB", SCRIPT, path / "unused.tar", path],
                cwd=path, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertTrue((path / "marker").exists())


class NativeReuseTests(unittest.TestCase):
    def setUp(self):
        self.info = {
            "rust_source_sha256": "same",
            "native_build_script_sha256": sha256(b"build").hexdigest(),
            "native_features": ["session"],
            "native_audio_core_sha256": "core",
            "native_flac_worker_sha256": "worker",
            "pcm_abi_sha256": "abi",
        }
        self.current = {
            "src_rust/lib.rs": b"source", "native-build.sh": b"build",
            "src/main.py": b"new", "RELEASE.json": json.dumps(self.info).encode(),
        }
        self.beta = {
            **self.current, "src/main.py": b"old", "README.md": b"old", "vendor/lib": b"crate",
            "RELEASE.json": json.dumps({**self.info, "version": "beta"}).encode(),
        }

    def test_only_import_vendor_from_matching_source(self):
        self.assertEqual(build["vendor_files"](self.current, self.beta), {"vendor/lib": b"crate"})

    def test_reject_native_drift_even_with_unchanged_manifest(self):
        for name in ("src_rust/lib.rs", "src_rust/extra.rs", "native-build.sh"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                build["vendor_files"]({**self.current, name: b"changed"}, self.beta)

    def test_reject_incomplete_offline_source(self):
        del self.beta["vendor/lib"]
        with self.assertRaises(ValueError):
            build["vendor_files"](self.current, self.beta)

    def test_reject_mismatched_manifest(self):
        for key in self.info:
            changed = json.dumps({**self.info, key: "different"}).encode()
            with self.subTest(key=key), self.assertRaises(ValueError):
                build["vendor_files"]({**self.current, "RELEASE.json": changed}, self.beta)


if __name__ == "__main__":
    unittest.main()
