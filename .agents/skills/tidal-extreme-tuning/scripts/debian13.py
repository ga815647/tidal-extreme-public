"""離線核對 public 送驗候選。選用 --prepare 解到全新目錄，不安裝服務或修改開機。"""

import argparse
from hashlib import sha256
import io
import ipaddress
import json
from pathlib import Path
import re
import tarfile


VERSION = "0.7.0-preview.2"
BASE = f"extreme-{VERSION}-public"
KERNEL = "7.3.4-nuc-rt-cpucross"
WORKER = "bin/srova-native-flac-worker"
CORE = "src_rust/rust_audio_core/target/release/librust_audio_core.so"
NATIVE = {WORKER: "native_flac_worker_sha256", CORE: "native_audio_core_sha256",
          "PCM_ABI": "pcm_abi_sha256"}


def sums(files):
    return "".join(f"{sha256(files[name]).hexdigest()}  {name}\n"
                   for name in sorted(files)).encode()


def metadata(info):
    return (json.dumps(info, indent=2, sort_keys=True) + "\n").encode()


def mode(name):
    return 0o755 if name == WORKER or name.endswith(".sh") else 0o644


def unpack(blob, root, manifest):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as archive:
        for member in archive:
            prefix, _, name = member.name.partition("/")
            if (prefix != root or not re.fullmatch(r"[-\w+./]+", name, re.ASCII)
                    or {"", ".", ".."}.intersection(name.split("/")) or name in files
                    or not member.isfile() or member.mode != mode(name)):
                raise ValueError(f"{root} 檔案路徑、類型或權限不符")
            files[name] = archive.extractfile(member).read()
    checksums = files.pop("SHA256SUMS")
    if sums(files) != checksums or files["RELEASE.json"] != manifest:
        raise ValueError(f"{root} 內層清單或版本不符")
    files["SHA256SUMS"] = checksums
    return files


def verify(directory, pin):
    names = {"RELEASE.json", BASE + ".tar.gz", BASE + "-source.tar.gz"}
    if (directory.is_symlink() or {p.name for p in directory.iterdir()} != names | {"SHA256SUMS"}
            or any(p.is_symlink() or not p.is_file() for p in directory.iterdir())):
        raise ValueError("請提供只含 public 四份原件的目錄")
    checksums = (directory / "SHA256SUMS").read_bytes()
    if sha256(checksums).hexdigest() != pin.lower():
        raise ValueError("SHA256SUMS 與外部提供的 SHA-256 不符")
    outer = {name: (directory / name).read_bytes() for name in names}
    if sums(outer) != checksums:
        raise ValueError("發行附件或外層清單不符")
    manifest = outer["RELEASE.json"]
    info = json.loads(manifest)
    expected = dict(edition="public", version=VERSION, platform="debian-13-amd64",
                    kernel_release=KERNEL, output="source-pages", remote="next",
                    runtime=BASE + ".tar.gz", source=BASE + "-source.tar.gz")
    if (metadata(info) != manifest or any(info[key] != value for key, value in expected.items())
            or info["session_host"] is not True or not all(
                re.fullmatch("[a-f0-9]{40}", info[key]) for key in ("source_revision", "player_revision"))):
        raise ValueError("版本、平台、版別或識別碼不符")

    rev = info["player_revision"]
    app = "nuc-candidate-" + rev[:7]
    runtime = unpack(outer[info["runtime"]], app, manifest)
    source = unpack(outer[info["source"]], BASE + "-source", manifest)
    required = ("src/main_headless.py", "packaging/extreme/apt-packages.txt",
                "packaging/python-bundle-requirements.lock", "REBUILD.md",
                "drivers/l3/COPYING", "drivers/l3/sound/core/nuc_pcm_source.h")
    if (not all(source[name] for name in required)
            or sum(name.startswith("drivers/l3/") for name in source) != 78):
        raise ValueError("播放器、相依清單或 L3 來源不完整")
    payload = {name: data for name, data in source.items() if name.startswith(("src/", "licenses/"))
               or name in {"NOTICE.md", "LICENSE", "THIRD-PARTY-RUST.md", "version.txt"}}
    for name, key in NATIVE.items():
        if sha256(runtime[name]).hexdigest() != info[key]:
            raise ValueError(f"{name} 與版本資料不符")
        payload[name] = runtime[name]
    # Mirror rebuild.py without executing any downloaded code.
    identity = metadata({key: value for key, value in info.items() if key != "player_revision"})
    if (sha256(sums(payload) + identity).hexdigest()[:40] != rev
            or runtime["REVISION"] != (rev + "\n").encode()
            or any(payload[name].strip() != VERSION.encode() for name in ("version.txt", "src/version.txt"))
            or payload != {k: v for k, v in runtime.items() if k not in ("SHA256SUMS", "REVISION", "RELEASE.json")}):
        raise ValueError("播放器與來源或識別碼不符")
    return info, app, runtime, source


def dropin(app, worker_hash, listen):
    path = f"/opt/tidal-extreme/{app}"
    return f"""# Requires the target RAM image's base service, cache broker and ram.env
[Unit]
AssertKernelVersion={KERNEL}

[Service]
User=tidal-extreme
Group=tidal-extreme
SupplementaryGroups=audio
WorkingDirectory={path}
EnvironmentFile=/etc/tidal-extreme/ram.env
Environment=SROVA_SESSION_HOST=1 SROVA_RAM_DAILY=1 SROVA_PORT=8081
Environment=SROVA_NATIVE_FLAC_WORKER={path}/{WORKER}
Environment=SROVA_NATIVE_FLAC_WORKER_SHA256={worker_hash}
ExecStartPre=/usr/bin/findmnt --noheadings --mountpoint / --types tmpfs
ExecStartPre=/usr/bin/test -S ${{SROVA_RAM_DAILY_CACHE_SOCKET}}
ExecStartPre=/usr/bin/sha256sum --strict --quiet -c SHA256SUMS
ExecStart=
ExecStart=/opt/tidal-extreme/venv/bin/python -I -B -u {path}/src/main_headless.py --host {listen} --port 8081
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("public", type=Path)
    parser.add_argument("--sha256", required=True, help="從可信管道另取得的 SHA256SUMS 整檔摘要")
    parser.add_argument("--prepare", type=Path, help="建立新目錄，保留原有目錄")
    parser.add_argument("--listen", type=ipaddress.IPv4Address, default="127.0.0.1",
                        help="候選服務的本機 IPv4，預設只供本機")
    args = parser.parse_args()
    if str(args.listen) != "127.0.0.1" and not any(
            args.listen in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        parser.error("只接受指定的私人區網位址或 127.0.0.1")
    try:
        info, app, runtime, source = verify(args.public, args.sha256)
        if args.prepare:
            args.prepare.mkdir(mode=0o700)
            for folder, files in (("source", source), (app, runtime)):
                for name, data in files.items():
                    path = args.prepare / folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with path.open("xb") as output:
                        output.write(data)
                    path.chmod(mode(name))
            config = dropin(app, info["native_flac_worker_sha256"], args.listen)
            with (args.prepare / "50-player.conf").open("x", encoding="ascii", newline="\n") as output:
                output.write(config)
    except (OSError, ValueError, TypeError, KeyError, tarfile.TarError, EOFError) as error:
        parser.exit(1, f"停止，請勿使用未完成的目錄。{error}\n")
    print(json.dumps(dict(edition=info["edition"], version=VERSION, player_revision=info["player_revision"],
                          source_revision=info["source_revision"], candidate=app, prepared=bool(args.prepare),
                          boot_ready=False, external=["kernel", "signed_l3_pair", "ram_image", "host_services"])))


if __name__ == "__main__":
    main()
