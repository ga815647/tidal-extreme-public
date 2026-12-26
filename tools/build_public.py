"""從公開 Git HEAD 與已發行的 Beta 1 重建並驗證 0.8.1 Debian 主機套件。"""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import tarfile
from tempfile import TemporaryDirectory


BETA = "extreme-0.7.0-preview.1-public"
BETA_SHA = "c95faceec3dc5a1c2e673b46f34141f8356550342c2f51c52e997ce683b93bf2"
BETA_RUNTIME_SHA = "c2c1d97e81a34efe6446526677f7adb1db1a12594fb311cf44e5a2eabf8ca49e"
BETA_SOURCE_SHA = "9b33cfdf6ed564008d96609d403149b4a61a8fe6c1b619c8f90a1fad71fda271"
PLAYER = "9a1676ea9280a919b460a3cb779347d58ba21ed6"
RUNTIME_SHA = "2cf11456d0b0bab4c0a819d94ca4769e7444ef7f72ae17ecf3593e271864dfda"
MANIFEST_SHA = "897c51ce2566b4dbb3cf39c33f5c579973ef6fcf638ae78caaba68c094c9e246"
PUBLIC_RUST_SHA = "f003216a690463550359380491494fc5dc9ff19afa70adab653f3cdbad41a9b6"
HOST_BUILD = "packaging/extreme/reference-host/build.py"


def git_source(root):
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    archive = root.parent / "commit.tar"
    subprocess.run(["git", "-c", "core.autocrlf=false", "archive", "--format=tar",
                    "-o", archive, commit], check=True)
    with tarfile.open(archive, mode="r:") as repo:
        if any(not (m.isdir() or m.isfile()) or m.name.startswith("vendor/") for m in repo):
            raise ValueError("Git 來源含連結、特殊檔案或 vendor/")
        repo.extractall(root, filter="data")
    source = {p.relative_to(root).as_posix(): p.read_bytes()
              for p in root.rglob("*") if p.is_file()}
    return commit, source


def beta_files(outer, name, pin, root, names, prefixes=()):
    blob = outer.extractfile(f"kit/public/{name}.tar.gz").read()
    if hashlib.sha256(blob).hexdigest() != pin:
        raise ValueError(f"{name} SHA-256 不符")
    selected = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as nested:
        for entry in nested:
            folder, _, path = entry.name.partition("/")
            if folder == root and (path in names or path.startswith(prefixes)):
                if not entry.isfile() or path in selected:
                    raise ValueError(f"Beta 1 檔案格式不符 {path}")
                selected[path] = nested.extractfile(entry).read()
    return selected


def vendor_files(source, beta, checksums):
    # 完整樹摘要包含未散布的測試，公開的 Rust 檔案另外逐一比對。
    if hashlib.sha256(source["RELEASE.json"]).hexdigest() != MANIFEST_SHA:
        raise ValueError("RELEASE.json SHA-256 不符")
    current = json.loads(source["RELEASE.json"])
    previous = json.loads(beta["RELEASE.json"])
    keys = ("native_features", "native_build_script_sha256",
            "native_flac_worker_sha256", "pcm_abi_sha256")
    if any(current[k] != previous[k] for k in keys):
        raise ValueError("原生建置設定、FLAC worker 或 ABI 與 Beta 1 不符")
    if hashlib.sha256(source["native-build.sh"]).hexdigest() != current["native_build_script_sha256"]:
        raise ValueError("native-build.sh SHA-256 不符")

    rust = {k: v for k, v in source.items() if k.startswith("src_rust/") and not k.startswith("src_rust/remote/")}
    if len(rust) != 34 or hashlib.sha256(checksums(rust)).hexdigest() != PUBLIC_RUST_SHA:
        raise ValueError("公開 Rust 來源 SHA-256 不符")

    def dependencies(tree):
        return {k: v for k, v in tree.items() if k.startswith("src_rust/") and not k.startswith("src_rust/remote/")
                and (not k.endswith(".rs") or k.endswith("/build.rs"))}

    if dependencies(rust) != dependencies(beta) or source["native-build.sh"] != beta["native-build.sh"]:
        raise ValueError("建置腳本或套件相依性與 Beta 1 不符")
    vendor = {name: data for name, data in beta.items() if name.startswith("vendor/")}
    if not vendor:
        raise ValueError("Beta 1 缺少 vendor/")
    return vendor


def compile_native(work, source, *, uid, gid):
    if uid == 0:
        raise ValueError("請以一般帳號建置")
    inputs = work.resolve() / "native-input"
    native = work.resolve() / "native"
    inputs.mkdir()
    native.mkdir()
    for name, data in source.items():
        if (name.startswith(("src_rust/", "vendor/")) and not name.startswith("src_rust/remote/")) or name == "native-build.sh":
            path = inputs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
    subprocess.run([
        "docker", "run", "--rm", "--pull=never", "--platform=linux/amd64",
        "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
        f"--user={uid}:{gid}", "--tmpfs=/tmp:exec,nosuid,nodev,mode=1777",
        "--mount", f"type=bind,src={inputs},dst=/input,readonly",
        "--mount", f"type=bind,src={native},dst=/output",
        "extreme-native:1.93.1",
    ], check=True)
    return native


def verify_remote(source, checksums):
    prefix = "src/ui_web/next/pkg/"
    program = {name[len(prefix):]: data for name, data in source.items() if name.startswith(prefix)}
    if (set(program) != {"remote-entry.js", "remote.js", "remote_bg.wasm", "THIRD-PARTY.txt"}
            or hashlib.sha256(checksums(program)).hexdigest() != json.loads(source["RELEASE.json"])["remote_sha256"]):
        raise ValueError("Remote assets do not match the release")


def build_public(outer, work, source, rebuild):
    old = beta_files(outer, BETA + "-source", BETA_SOURCE_SHA, BETA + "-source",
                     {"RELEASE.json", "native-build.sh"}, ("src_rust/", "vendor/"))
    source.update(vendor_files(source, old, rebuild["checksums"]))
    beta_files(outer, BETA, BETA_RUNTIME_SHA, "nuc-candidate-6c8fc61", set())
    native = compile_native(work, source, uid=os.getuid(), gid=os.getgid())
    info = json.loads(source["RELEASE.json"])
    verify_remote(source, rebuild["checksums"])
    files = rebuild["runtime_files"](source, rebuild["native_files"](native, info))
    if info.pop("player_revision") != PLAYER or rebuild["revision"](files, info) != PLAYER:
        raise ValueError("播放器部署識別碼不符")
    info["player_revision"] = PLAYER
    runtime = rebuild["runtime_archive"](files, info)
    digest = rebuild["sha256"](runtime)
    print(f"播放器 SHA-256 `{digest}`")
    if digest != RUNTIME_SHA:
        raise ValueError("播放器封包 SHA-256 不符")

    public = work / "public"
    public.mkdir()
    payload = {
        "RELEASE.json": source["RELEASE.json"],
        info["runtime"]: runtime,
        info["source"]: rebuild["archive"](info["source"].removesuffix(".tar.gz"), source),
    }
    payload["SHA256SUMS"] = rebuild["checksums"](payload)
    for name, data in payload.items():
        (public / name).write_bytes(data)
    return rebuild["sha256"](payload["SHA256SUMS"])


def package(outer, work, output):
    root = work / "git"
    commit, source = git_source(root)
    print(f"公開 Git `{commit}`\n")
    public_pin = build_public(outer, work, source, runpy.run_path(str(root / "rebuild.py")))
    host = runpy.run_path(str(root / HOST_BUILD))
    inputs = work / "inputs"
    inputs.mkdir()
    for name in host["PINS"]:
        (inputs / name).write_bytes(outer.extractfile(f"kit/inputs/{name}").read())
    kit = work / "kit"
    pin = host["build"](inputs, work / "public", public_pin, kit)
    runpy.run_path(str(kit / HOST_BUILD))["verify_kit"](pin)
    kit.rename(output)
    print(f"\n部署 `{PLAYER}` 的原生元件、播放器、來源包與 Debian 主機套件均已核對。")
    print(f"\n套件 SHA256SUMS 的 SHA-256 `{pin}`")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("beta", type=Path, help="Beta 1 Debian amd64 .tar")
    parser.add_argument("kit", type=Path, help="尚不存在的輸出目錄")
    args = parser.parse_args()
    if args.kit.exists() or args.kit.is_symlink():
        parser.error("請指定尚不存在的套件目錄")
    with args.beta.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != BETA_SHA:
            parser.exit(1, "Beta 1 SHA-256 不符\n")
        stream.seek(0)
        with (tarfile.open(fileobj=stream, mode="r:") as outer,
              TemporaryDirectory(dir=args.kit.parent) as tmp):
            package(outer, Path(tmp), args.kit)


if __name__ == "__main__":
    main()
