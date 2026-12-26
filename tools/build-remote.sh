#!/usr/bin/env bash
# Compile the phone remote for both editions into src_rust/remote/dist/. The public
# source archive has no personal library, and compiles only its own edition.
# --install EDITION also copies one edition to where the player serves it.
# REMOTE_PROFILE=dev-web compiles faster for the browser tests, and is not for release.
set -euo pipefail
umask 022
export LC_ALL=C

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
remote=$root/src_rust/remote
profile=${REMOTE_PROFILE:-release}
limit=1500000
install=
case "${1:-}" in
    '') ;;
    --install)
        install=${2:-}
        [[ "$install" == public || "$install" == personal ]] ||
            { printf 'Name the edition: public or personal.\n' >&2; exit 2; } ;;
    *) printf 'Usage: %s [--install public|personal]\n' "$0" >&2; exit 2 ;;
esac

want=$(sed -n 's/^wasm-bindgen = "=\(.*\)"$/\1/p' "$remote/web/Cargo.toml")
have=$(wasm-bindgen --version 2>/dev/null | cut -d' ' -f2 || true)
if [[ "$have" != "$want" ]]; then
    printf 'Install the matching tool: cargo install wasm-bindgen-cli --version %s --locked\n' "$want" >&2
    exit 1
fi

native() { if command -v cygpath >/dev/null; then cygpath -m -- "$1"; else printf '%s' "$1"; fi; }
# No path of the machine that compiled it may remain in the page.
cargo_home=$(native "${CARGO_HOME:-$HOME/.cargo}")
sysroot=$(native "$(cd "$remote" && "${RUSTC:-rustc}" --print sysroot)")
export RUSTFLAGS="--remap-path-prefix=$(native "$root")=/usr/src/tidal-extreme \
--remap-path-prefix=$cargo_home/registry/src=/usr/src/crates --remap-path-prefix=$cargo_home=/usr/src/cargo \
--remap-path-prefix=$sysroot=/usr/src/rust"
unset CARGO_ENCODED_RUSTFLAGS

hash() { sha256sum -- "$1" | cut -c1-16; }

build() {
    local edition=$1 target=$remote/target/web-$1 out=$remote/dist/$1 features=()
    [[ "$edition" == personal ]] && features=(--features collection)
    # One target directory per edition lets both compile at the same time.
    (cd "$remote" && CARGO_TARGET_DIR=$(native "$target") "${CARGO:-cargo}" build --quiet --locked --package remote-web \
        --profile "$profile" --target wasm32-unknown-unknown "${features[@]}")
    rm -rf -- "$out.new"
    wasm-bindgen --target web --no-typescript --remove-name-section --remove-producers-section \
        --out-name remote --out-dir "$(native "$out.new")" \
        "$(native "$target/wasm32-unknown-unknown/$profile/remote_web.wasm")"
    local size
    size=$(wc -c < "$out.new/remote_bg.wasm")
    if [[ "$profile" == release && "$size" -gt "$limit" ]]; then
        printf '%s remote is %d bytes, over the %d byte limit.\n' "$edition" "$size" "$limit" >&2
        exit 1
    fi
    # The entry is never cached, and names the exact build of the files that are.
    cat > "$out.new/remote-entry.js" <<ENTRY
import("./remote.js?v=$(hash "$out.new/remote.js")")
    .then(remote => remote.default({module_or_path:new URL("./remote_bg.wasm?v=$(hash "$out.new/remote_bg.wasm")",import.meta.url)}))
    .catch(error => {
        console.error(error);
        window.remoteFailed("load");
    });
ENTRY
    "${PYTHON:-python3}" -I "$root/tools/remote_licenses.py" "$(native "$remote")" "$edition" > "$out.new/THIRD-PARTY.txt"
    (cd "$out.new" && sha256sum THIRD-PARTY.txt remote-entry.js remote.js remote_bg.wasm > SHA256SUMS)
    rm -rf -- "$out"
    mv -- "$out.new" "$out"
    printf '%s %d bytes\n' "$edition" "$size"
}

mkdir -p "$remote/dist"
editions=(public)
[[ -f "$remote/web/src/library_panel.rs" ]] && editions+=(personal)
if [[ -n "$install" && " ${editions[*]} " != *" $install "* ]]; then
    printf 'This source has no %s edition.\n' "$install" >&2
    exit 2
fi
# The browser tests refuse a build of any other source.
rm -f -- "$remote/dist/SOURCE"
sources=$(cd "$root" && find src_rust/remote/{core/src,web/src,Cargo.lock,Cargo.toml,core/Cargo.toml,rust-toolchain.toml,web/Cargo.toml} \
    tools/build-remote.sh tools/remote_licenses.py -type f -print0 | sort -z | xargs -0 sha256sum -- | sha256sum | cut -c1-64)
builds=()
for edition in "${editions[@]}"; do
    build "$edition" & builds+=($!)
done
failed=0
for pid in "${builds[@]}"; do
    wait "$pid" || failed=1
done
[[ "$failed" == 0 ]] || exit 1
printf '%s\n' "$sources" > "$remote/dist/SOURCE"

if [[ -n "$install" ]]; then
    pkg=$root/src/ui_web/next/pkg
    rm -rf -- "$pkg"
    mkdir -- "$pkg"
    cp -- "$remote/dist/$install"/{remote-entry.js,remote.js,remote_bg.wasm,THIRD-PARTY.txt} "$pkg/"
fi
