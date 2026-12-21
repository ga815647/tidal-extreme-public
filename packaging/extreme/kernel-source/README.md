# Linux 7.3.4-nuc-rt-cpucross for the public Debian 13 host kit

Use the matching `linux-7.3.4-nuc-rt-cpucross-source.tar.gz` asset.
It includes Debian source package `linux` version `7.3.4-1~bpo13+1` and the
final kernel configuration from the shipped image. Debian's 75 patches are
the full patch series for this kernel. No additional project patch applies to
the image or headers. The final configuration already includes the module
selection, PREEMPT_RT, HZ=250 and NO_HZ_FULL. Do not run localmodconfig again.

The separate L3 replacements for xHCI and USB Audio are in `drivers/l3/` of
the matching public player source archive. See its `REBUILD.md` after the
kernel build. The image package itself contains the base drivers.

## Verify the source

First verify the outer archive against the release checksums. Extract it in a
fresh Linux directory. From its top-level directory, run the following blocks
in order in the same Bash session as a regular user. Use the Debian developer
keyring from a trusted Debian installation.

```bash
set -euo pipefail
sha256sum --strict -c SHA256SUMS
dsc=linux_7.3.4-1~bpo13+1.dsc
gpgv --keyring /usr/share/keyrings/debian-keyring.gpg "$dsc"
dpkg-source -x "$dsc" linux
test "$(wc -l < linux/.pc/applied-patches)" -eq 75
```

The signed source descriptor lists both original tarball hashes. The two
tarballs are intact, including public Linux SGX and OpenVPN self-test data
and Debian's CI test certificate and test key. Never use these public test
fixtures for signing or authentication. The project signing key is excluded.
See `linux/COPYING`, `linux/LICENSES/` and `linux/debian/copyright` for the
Linux GPL-2.0 license, exceptions and individual component terms.

## Prepare the build

Use Debian 13 amd64 with build-essential, dpkg-dev, debhelper, debian-keyring,
gpgv, bc, bison, flex, kmod, libdw-dev, libelf-dev, libssl-dev, openssl,
python3, rsync, pkg-config, xz-utils, zstd, cpio, perl and the tools below.
The package build used these Debian toolchain versions.

| Packages | Version |
| --- | --- |
| gcc-14 | 14.2.0-19 |
| binutils | 2.44-3 |
| clang-19, llvm-19, libclang-19-dev | 1:19.1.7-3+b1 |
| rustc, rust-src, rustfmt | 1.85.1+dfsg1-1+deb13u1 |
| bindgen | 0.71.1-6 |
| pahole | 1.30-1 |

```bash
umask 077
export LC_ALL=C LIBCLANG_PATH=/usr/lib/llvm-19/lib
export KDIR="$PWD/out"
release=7.3.4-nuc-rt-cpucross
package=7.3.4-1~bpo13+1+nuccpucross
mkdir "$KDIR"
cp "config-$release" "$KDIR/.config"
kmake=(make -C linux O="$KDIR" CC=x86_64-linux-gnu-gcc-14
       RUSTC=/usr/bin/rustc BINDGEN=/usr/bin/bindgen CLANG=/usr/bin/clang-19)
"${kmake[@]}" rustavailable
"${kmake[@]}" olddefconfig
cmp "config-$release" "$KDIR/.config"
kmake+=(LOCALVERSION=-nuc-rt-cpucross)
test "$("${kmake[@]}" -s --no-print-directory kernelrelease)" = "$release"
```

If the configuration changes, check the listed tools before proceeding.
The kernel's own packaging scripts are under `linux/scripts/package/`.
A fresh build generates its own module signing key in the output tree.
Keep that directory private. Build metadata, paths, timestamps and keys
can change binary hashes. The hashes below identify the distributed packages.

```bash
export KBUILD_BUILD_USER=builder KBUILD_BUILD_HOST=localhost
export DEBFULLNAME='Local Builder' DEBEMAIL=builder@example.invalid
DEB_BUILD_OPTIONS=parallel=4 "${kmake[@]}" -j4 KDEB_PKGVERSION="$package" \
  DPKG_FLAGS=-Ppkg.linux-upstream.nokerneldbg bindeb-pkg
cmp "config-$release" "$KDIR/.config"
test -s "$KDIR/vmlinux"
test -s "$KDIR/Module.symvers"
for part in image headers; do
    deb="linux-${part}-${release}_${package}_amd64.deb"
    test "$(dpkg-deb -f "$deb" Version)" = "$package"
done
```

Keep the extracted source and `$KDIR` in place for external module builds.
These commands build packages locally and leave the running kernel unchanged.

## Shipped package SHA-256

```text
07dd5737b641ff15dd5927a72152d3379123a761cfc022c141d092e36a963c20  linux-image-7.3.4-nuc-rt-cpucross_7.3.4-1~bpo13+1+nuccpucross_amd64.deb
bf019f79febfaef7e568d4e0865a9cb0d3fdd678b684e696d2270d5fa365ffd9  linux-headers-7.3.4-nuc-rt-cpucross_7.3.4-1~bpo13+1+nuccpucross_amd64.deb
```
