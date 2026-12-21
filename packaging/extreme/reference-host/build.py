"""Build or verify a self-contained local companion to the four public files."""

import argparse
from hashlib import sha256
from pathlib import Path
import runpy
import tarfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
VERIFIER = ".agents/skills/tidal-extreme-tuning/scripts/debian13.py"
RELEASE = runpy.run_path(str(ROOT / VERIFIER))
KERNEL = RELEASE["KERNEL"]
SUFFIX = f"{KERNEL}_7.3.4-1~bpo13+1+nuccpucross_amd64.deb"
PINS = {
    "linux-headers-" + SUFFIX: "bf019f79febfaef7e568d4e0865a9cb0d3fdd678b684e696d2270d5fa365ffd9",
    "linux-image-" + SUFFIX: "07dd5737b641ff15dd5927a72152d3379123a761cfc022c141d092e36a963c20",
    "snd-usb-audio.ko": "70f3b88c9b7f5470e91fa813099fe3668a730f86cb4bc42e76c08588cca708e8",
    "xhci-hcd.ko": "b2065f5a6148c83f3018e6238d769a60c6d39a3dd6377ffd25b8a389e3a31c15",
}
ASSETS = ("build.py", "README.md", "host.py", "storage.py", "target.py", "ram-root.sh", "runtime.py")
FREEZE = ("nuc-playback-freeze.socket", "nuc-playback-freeze.service", "playback-freeze.py")


def read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Expected regular file {path.name}")
    return path.read_bytes()


def payload(inputs, public, pin):
    if inputs.is_symlink() or {item.name for item in inputs.iterdir()} != set(PINS):
        raise ValueError("Expected exactly the four reference inputs")
    files = {}
    for name, digest in PINS.items():
        data = read(inputs / name)
        if sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected reference input {name}")
        files["inputs/" + name] = data
    release = RELEASE["verify"](public, pin)
    files.update({"public/" + item.name: read(item) for item in public.iterdir()})
    paths = [ROOT / VERIFIER, *(HERE / name for name in ASSETS),
             *(HERE.parent / "steady-freeze" / name for name in FREEZE)]
    for path in paths:
        files[path.relative_to(ROOT).as_posix()] = read(path).replace(b"\r\n", b"\n")
    return files, release


def build(inputs, public, pin, output):
    files, _ = payload(inputs, public, pin)
    files["SHA256SUMS"] = RELEASE["sums"](files)
    output.mkdir(mode=0o700)
    for name, content in files.items():
        target = output / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as stream:
            stream.write(content)
    return sha256(files["SHA256SUMS"]).hexdigest()


def verify_kit(pin):
    manifest = read(ROOT / "SHA256SUMS")
    if sha256(manifest).hexdigest() != pin.lower():
        raise ValueError("Wrong kit SHA256SUMS pin")
    public = ROOT / "public"
    files, release = payload(ROOT / "inputs", public, sha256(read(public / "SHA256SUMS")).hexdigest())
    actual = {file.relative_to(ROOT).as_posix(): read(file) for file in ROOT.rglob("*")
              if file.is_symlink() or not file.is_dir()}
    actual.pop("SHA256SUMS")
    if actual != files or manifest != RELEASE["sums"](actual):
        raise ValueError("Kit inventory or digest mismatch")
    return release


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path)
    parser.add_argument("--public", type=Path)
    parser.add_argument("--sha256", help="independently verified digest of public/SHA256SUMS")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--verify", help="independently verified digest of kit SHA256SUMS")
    args = parser.parse_args()
    build_args = args.inputs, args.public, args.sha256, args.output
    try:
        if args.verify and not any(build_args):
            info, *_ = verify_kit(args.verify)
            print("Verified public player", info["player_revision"])
        elif all(build_args) and not args.verify:
            print(build(*build_args))
        else:
            parser.error("use --inputs --public --sha256 --output together or --verify alone")
    except (OSError, ValueError, KeyError, TypeError, EOFError, tarfile.TarError) as error:
        parser.exit(1, f"Stopped. Discard incomplete output. {error}\n")


if __name__ == "__main__":
    main()
