# Rebuild this Extreme release

## Starting from Git

This tree contains the player, drivers and host scripts. The release tag
predates this source import. Git omits the 221 crates in `vendor/` and the
archive's `SHA256SUMS`. The original introduction is [README.beta.md](README.beta.md).

Download the Debian tar from [Beta 1](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1).
Run just the [verification and extraction block](INSTALL.md#下載和驗包)
on Debian 13. Keep that shell open. It sets `SRC` to a clean, verified source
tree, including the original README, checksums and dependencies.

- **Reproduce the release offline.** Run `cd "$SRC"` and follow [Player](#player)
  below, including the toolchain and directory requirements. The runtime
  hash is in `"$P/SHA256SUMS"`. Keep the extracted tree unchanged.
- **Build the native components from a Git commit.** With the same toolchain
  and packages listed below, run the following from the root of a checkout
  containing the source. This uses committed files only. The output is for
  development and may differ from the release.

```sh
set -eu
test -d "$SRC/vendor"
scratch=$(mktemp -d)
git archive HEAD -o "$scratch/source.tar"
mkdir "$scratch/source"
tar -xf "$scratch/source.tar" -C "$scratch/source"
cp -R "$SRC/vendor" "$scratch/source/"
(cd "$scratch/source" && bash native-build.sh "$scratch/native-out")
```

For the driver build, use the [kernel source guide](packaging/extreme/kernel-source/README.md)
first, then [L3 module sources](#l3-module-sources).

## Release archive

Use the source archive matching your edition. Work in its extracted root on Debian 13
amd64. Start with a fresh directory and keep the outputs outside it. Verify the
download against the release SHA256SUMS first. Both archives contain RELEASE.json.

## Player

Prepare the build host before disconnecting. Use Rust 1.93.1 for
`x86_64-unknown-linux-gnu`, Python 3.13, GCC and the Debian packages below.
The source includes 221 vendored crates, their notices, the Cargo lock and the
build script. Cargo runs offline. The Python dependency lock under `packaging/`
is for the installed player. See [installation and rollback](docs/INSTALL.md)
for host requirements.

```sh
sudo apt-get install build-essential binutils pkg-config clang libclang-dev libasound2-dev libflac14 libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev liblilv-dev libpipewire-0.3-dev libpulse-dev
```

In a fresh, disposable build environment, start in the extracted source root.
Use the exact working directories below as an ordinary user. The compiler
embeds path-dependent information even with path remapping. The historical
directory name is a compiler input only. Use the current source archive for
every step. No Git checkout, account or network connection is needed. All
temporary paths must be unused.

```sh
set -eu
export HOME=/tmp/home CARGO_HOME=/tmp/cargo CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=5
work=/tmp/tidal-extreme-0.6.0-rc.6-rust-source
mkdir -m 700 "$HOME" "$CARGO_HOME" "$work"
cp -R . "$work/"
cd "$work"
sha256sum --strict --quiet -c SHA256SUMS
bash native-build.sh /tmp/native-out
python3 -IB rebuild.py /tmp/native-out /tmp/rebuilt.tar.gz
sha256sum /tmp/rebuilt.tar.gz
```

Compare the result with the runtime hash in the downloaded release checksums.
Different compilers or system libraries can change the native binaries. If a
pin fails, compare `/tmp/native-out/BUILD-RECEIPT.txt` and the toolchain before
trying again in a fresh directory.

In RELEASE.json, `rust_source_sha256` identifies the four complete Rust trees
checked at packaging time. It hashes a path-sorted SHA256SUMS list from Git,
including integration tests. The source archive omits those tests. Use its
own SHA256SUMS to verify the distributed files. The build script has its own
`native_build_script_sha256` pin. The rebuild checks the audio core, FLAC
worker and PCM ABI against their individual hashes.

`source_revision` records the Git commit used to package this candidate. The
`player_revision` in that manifest and the runtime's REVISION file identify a
deployment. These 40 hex digits come from SHA-256 over sorted payload checksums
and the edition manifest before adding the deployment ID. The runtime unpacks
under `nuc-candidate-<first seven digits>`. Keep this name and verify its own
SHA256SUMS. Compare both revisions even when the version string is unchanged.

## L3 module sources

The 77 source files in `drivers/l3/` are already patched. See
[the kernel licence](drivers/l3/COPYING). They target
`7.3.4-nuc-rt-cpucross`. Prepare its matching kernel build tree including the
configuration, generated headers, Module.symvers and full vmlinux separately.
Use the matching GCC 14 toolchain and pahole. Set KDIR to that tree's absolute
path. The kernel, headers, built modules and signing keys are external
prerequisites for a host deployment.

After building the kernel, keep its source and output directories in place.
In the same Bash session, keep `KDIR` exported and change back to the
player source root containing `drivers/l3/` before running this block.

```sh
set -eu
: "${KDIR:?Set KDIR to the prepared kernel build directory}"
export LOCALVERSION=-nuc-rt-cpucross
test "$(make -s -C "$KDIR" kernelrelease)" = 7.3.4-nuc-rt-cpucross
test -s "$KDIR/vmlinux"
test -s "$KDIR/Module.symvers"
work=$(mktemp -d)
cp -R drivers/l3/. "$work/"
make -C "$KDIR" M="$work/drivers/usb/host" CC=gcc-14 PAHOLE=pahole W=1 modules
awk '$2 ~ /^hs_linux_/' "$work/drivers/usb/host/Module.symvers" > "$work/hs.symvers"
test "$(wc -l < "$work/hs.symvers")" -eq 4
make -C "$KDIR" M="$work/sound/usb" CC=gcc-14 PAHOLE=pahole W=1 \
  KBUILD_EXTRA_SYMBOLS="$work/hs.symvers" modules
sha256sum "$work/drivers/usb/host/xhci-hcd.ko" "$work/sound/usb/snd-usb-audio.ko"
```

These commands only build unsigned modules in a temporary directory. The result
depends on the kernel configuration, toolchain and build paths. Leave the
running kernel, loaded modules and boot settings unchanged during this check.
