#!/usr/bin/env python3
"""List the crates compiled into the phone remote, with the license text each one ships."""
import json
import os
from pathlib import Path
import subprocess
import sys

NAMES = ("license", "licence", "copying", "notice", "copyright", "unlicense")


def main(remote, edition):
    command = [os.environ.get("CARGO", "cargo"), "metadata", "--locked", "--format-version=1", "--filter-platform=wasm32-unknown-unknown"]
    if edition == "personal":
        command += ["--features", "remote-web/collection"]
    data = json.loads(subprocess.check_output(command, cwd=remote))
    packages = {package["id"]: package for package in data["packages"]}
    nodes = {node["id"]: node for node in data["resolve"]["nodes"]}
    root = next(key for key, package in packages.items() if package["name"] == "remote-web")
    # Follow only what is linked. Tests and other workspace members are not shipped.
    linked, queue = set(), [root]
    while queue:
        key = queue.pop()
        if key in linked:
            continue
        linked.add(key)
        queue += [dep["pkg"] for dep in nodes[key]["deps"] if any(k["kind"] != "dev" for k in dep["dep_kinds"])]
    crates = sorted((packages[key] for key in linked if packages[key]["source"]),
                    key=lambda package: (package["name"], package["version"]))
    out = ["Third-party software in the Extreme phone remote", ""]
    texts = {}
    for package in crates:
        out.append(f"{package['name']} {package['version']}  {package['license'] or 'see its license text'}")
        folder = Path(package["manifest_path"]).parent
        for path in sorted(folder.iterdir()):
            if path.is_file() and path.name.lower().startswith(NAMES):
                text = path.read_text("utf-8", errors="replace").replace("\r\n", "\n").strip()
                texts.setdefault(text, []).append(f"{package['name']} {package['version']}")
    for text, users in texts.items():
        out += ["", "=" * 78, ", ".join(users), "", text]
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    print("\n".join(out))


if __name__ == "__main__":
    main(*sys.argv[1:])
