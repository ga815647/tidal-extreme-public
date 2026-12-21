"""Reproduce one runtime from its extracted source and native-build.sh output."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile


CORE = "src_rust/rust_audio_core/target/release/librust_audio_core.so"
WORKER = "bin/srova-native-flac-worker"


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def checksums(files):
    return "".join(f"{sha256(files[name])}  {name}\n" for name in sorted(files)).encode()


def metadata(info):
    return (json.dumps(info, indent=2, sort_keys=True) + "\n").encode()


def archive(root, files, *, level=6):
    stream = io.BytesIO()
    with gzip.GzipFile(filename="", fileobj=stream, mode="wb", mtime=0, compresslevel=level) as gz:
        # One write keeps stored runtime block boundaries independent of Python's
        # gzip buffering. Stream the much larger, compressed source instead.
        sink = io.BytesIO() if level == 0 else gz
        with tarfile.open(fileobj=sink, mode="w|") as tar:
            for name, blob in sorted({**files, "SHA256SUMS": checksums(files)}.items()):
                entry = tarfile.TarInfo(f"{root}/{name}")
                entry.size = len(blob)
                entry.mode = 0o755 if name == WORKER or name.endswith(".sh") else 0o644
                tar.addfile(entry, io.BytesIO(blob))
        if level == 0:
            gz.write(sink.getbuffer())
    return stream.getvalue()


def native_files(directory, info):
    files = {}
    for name, key in ((CORE, "native_audio_core_sha256"), (WORKER, "native_flac_worker_sha256"),
                      ("PCM_ABI", "pcm_abi_sha256")):
        blob = (directory / Path(name).name).read_bytes()
        if sha256(blob) != info[key]:
            raise ValueError(f"Native SHA-256 mismatch for {name}")
        files[name] = blob
    return files


def runtime_files(source, native):
    files = {name: blob for name, blob in source.items()
             if name.startswith(("src/", "licenses/"))
             or name in {"NOTICE.md", "LICENSE", "THIRD-PARTY-RUST.md", "version.txt"}}
    files.update(native)
    return files


def revision(files, info):
    # Bind the deployment to its payload and provenance before inserting the ID.
    return sha256(checksums(files) + metadata(info))[:40]


def runtime_archive(files, info):
    rev = info["player_revision"]
    payload = {**files, "RELEASE.json": metadata(info), "REVISION": (rev + "\n").encode()}
    # Stored DEFLATE blocks avoid compressor differences between zlib and zlib-ng.
    return archive("nuc-candidate-" + rev[:7], payload, level=0)


def rebuild(root, native, output):
    source = {}
    for line in (root / "SHA256SUMS").read_text("ascii").splitlines():
        digest, name = line.split("  ", 1)
        path = root / name
        if not path.resolve().is_relative_to(root) or path.is_symlink() or name in source:
            raise ValueError(f"Invalid source path {name}")
        blob = path.read_bytes()
        if sha256(blob) != digest:
            raise ValueError(f"Source SHA-256 mismatch for {name}")
        if not name.startswith("vendor/"):
            source[name] = blob
    info = json.loads(source["RELEASE.json"])
    files = runtime_files(source, native_files(native, info))
    expected = info.pop("player_revision")
    if revision(files, info) != expected:
        raise ValueError("Runtime differs from the release")
    info["player_revision"] = expected
    with output.open("xb") as stream:
        stream.write(runtime_archive(files, info))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("native", type=Path)
    parser.add_argument("output", type=Path, help="new .tar.gz file")
    args = parser.parse_args()
    rebuild(Path(__file__).resolve().parent, args.native, args.output)
