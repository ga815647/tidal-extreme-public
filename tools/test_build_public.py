"""離線測試。使用公開來源、暫存目錄和合成資料。"""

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
from unittest.mock import patch


SCRIPT = Path(__file__).with_name("build_public.py")
build = runpy.run_path(str(SCRIPT))


class PublicBuildTests(unittest.TestCase):
    def test_web_assets_match_the_release(self):
        root = SCRIPT.parents[1]
        files = {p.relative_to(root).as_posix(): p.read_bytes() for p in (root / "src/ui_web/next/pkg").iterdir()}
        files["RELEASE.json"] = (root / "RELEASE.json").read_bytes()
        checksums = runpy.run_path(str(root / "rebuild.py"))["checksums"]
        build["verify_remote"](files, checksums)
        for name in list(files):
            if name.startswith("src/"):
                with self.assertRaises(ValueError):
                    build["verify_remote"]({**files, name: b"changed"}, checksums)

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


class NativeBuildTests(unittest.TestCase):
    def setUp(self):
        root = SCRIPT.resolve().parents[1]
        checksums = runpy.run_path(str(root / "rebuild.py"))["checksums"]
        self.vendor_files = lambda source, beta: build["vendor_files"](source, beta, checksums)
        paths = [root / "RELEASE.json", root / "native-build.sh",
                 *(root / "src_rust").rglob("*")]
        self.current = {p.relative_to(root).as_posix(): p.read_bytes().replace(b"\r\n", b"\n")
                        for p in paths if p.is_file()}
        self.info = json.loads(self.current["RELEASE.json"])
        self.rust = "src_rust/tidal_transfer/src/lib.rs"
        self.beta = {
            **self.current, self.rust: b"old", "vendor/lib": b"crate",
            "RELEASE.json": json.dumps({**self.info, "rust_source_sha256": "old",
                                        "native_audio_core_sha256": "old"}).encode(),
        }

    def test_only_import_vendor_from_matching_source(self):
        self.assertEqual(self.vendor_files(self.current, self.beta), {"vendor/lib": b"crate"})

    def test_reject_native_drift_even_with_unchanged_manifest(self):
        for name in (self.rust, "src_rust/extra.rs", "native-build.sh"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.vendor_files({**self.current, name: b"changed"}, self.beta)
        del self.current[self.rust]
        with self.assertRaises(ValueError):
            self.vendor_files(self.current, self.beta)

    def test_reject_beta_build_drift(self):
        for name in ("src_rust/rust_audio_core/build.rs", "src_rust/tidal_transfer/Cargo.lock",
                     "native-build.sh"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.vendor_files(self.current, {**self.beta, name: b"changed"})

    def test_failed_compilation_stops_packaging(self):
        with TemporaryDirectory() as tmp, patch("subprocess.run") as run:
            run.side_effect = subprocess.CalledProcessError(1, "docker")
            with self.assertRaises(subprocess.CalledProcessError):
                build["compile_native"](Path(tmp), self.current, uid=1000, gid=1000)
            self.assertTrue(run.call_args.kwargs["check"])
            command = run.call_args.args[0]
            for flag in ("--network=none", "--read-only", "--user=1000:1000", "--pull=never"):
                self.assertIn(flag, command)

    def test_reject_incomplete_offline_source(self):
        del self.beta["vendor/lib"]
        with self.assertRaises(ValueError):
            self.vendor_files(self.current, self.beta)

    def test_reject_mismatched_manifest(self):
        for key in self.info:
            changed = json.dumps({**self.info, key: "different"}).encode()
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.vendor_files({**self.current, "RELEASE.json": changed}, self.beta)


if __name__ == "__main__":
    unittest.main()
