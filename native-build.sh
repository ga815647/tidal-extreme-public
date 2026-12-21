#!/usr/bin/env bash
set -euo pipefail
umask 022
export LC_ALL=C

root=$(dirname "$(realpath -e -- "$0")")
if [[ $# != 1 || -e "$1" || -L "$1" ]]; then
    printf 'Usage: bash %s NEW_OUTPUT_DIRECTORY\n' "$0" >&2
    exit 2
fi
. /etc/os-release
[[ "$ID" == debian && "$VERSION_ID" == 13 && $(dpkg --print-architecture) == amd64 ]]
toolchain=$(rustc --version)
[[ "$toolchain" == 'rustc 1.93.1 ('* ]]

output=$(realpath -m -- "$1")
mkdir -- "$output"
crate="$root/src_rust/rust_audio_core"
target="$output/cargo-target"
vendor=$(realpath -e "$root/vendor")
cat > "$output/remap" <<'WRAPPER'
#!/bin/bash
exec "$@" "--remap-path-prefix=$EXTREME_SOURCE=/usr/src/tidal-extreme"
WRAPPER
chmod 700 "$output/remap"
export RUSTC_WRAPPER="$output/remap" EXTREME_SOURCE="$root"
env -u CARGO_ENCODED_RUSTFLAGS RUSTFLAGS='-C target-cpu=x86-64' CARGO_TARGET_DIR="$target" \
    cargo --config 'source.crates-io.replace-with="vendored-sources"' \
    --config "source.vendored-sources.directory=\"$vendor\"" \
    rustc --locked --offline --features playback-session,tidal-transfer --target x86_64-unknown-linux-gnu --release --manifest-path "$crate/Cargo.toml" --lib -- \
    "--remap-path-prefix=$root=/usr/src/tidal-extreme"

install -m 0644 "$target/x86_64-unknown-linux-gnu/release/librust_audio_core.so" "$output/librust_audio_core.so"
strip --strip-unneeded "$output/librust_audio_core.so"
flac=$(ldconfig -p | awk '$1 == "libFLAC.so.14" && /x86-64/ && !seen { print $NF; seen = 1 }')
test -f "$flac"
mkdir -- "$output/flac-link"
ln -s -- "$flac" "$output/flac-link/libFLAC.so"
env -u RUSTFLAGS -u CARGO_ENCODED_RUSTFLAGS rustc --edition=2021 --target x86_64-unknown-linux-gnu \
    -C target-cpu=x86-64 -C opt-level=3 -C strip=symbols \
    "--remap-path-prefix=$root=/usr/src/tidal-extreme" -L "native=$output/flac-link" \
    "$root/src_rust/native_flac_worker/main.rs" -o "$output/srova-native-flac-worker"

(
    cd "$output"
    nm -D --defined-only librust_audio_core.so > exports.txt
    awk '$3 ~ /^rac_load_prepared_pcm(_v[0-9]+)?$/ { print $3 }' exports.txt | sort > PCM_ABI
    grep -qx rac_load_prepared_pcm PCM_ABI
    grep -qx rac_load_prepared_pcm_v2 PCM_ABI
    grep -q ' rac_get_prepared_output_status$' exports.txt
    grep -q ' rac_session_new_interactive$' exports.txt
    grep -q ' rac_transfer_fetch_progress$' exports.txt
    readelf -dW srova-native-flac-worker > flac-linkage.txt
    grep -Fq 'Shared library: [libFLAC.so.14]' flac-linkage.txt
    ldd -r librust_audio_core.so srova-native-flac-worker > linkage.txt
    if grep -E 'not found|undefined symbol' linkage.txt; then
        exit 1
    fi
    sha256sum librust_audio_core.so srova-native-flac-worker PCM_ABI > SHA256SUMS
    sha256sum --strict --check SHA256SUMS
    {
        cargo -V
        rustc -Vv
        dpkg-query -W libc6 libflac14 libasound2t64 libgstreamer1.0-0 libpipewire-0.3-0t64 libpulse0 liblilv-0-0
    } > BUILD-RECEIPT.txt
)
