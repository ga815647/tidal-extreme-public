FROM rust:1.93.1-slim-trixie@sha256:7f2c9f2f0dad8f4afa6faf5efa971e7e566398a36e54fb7684061407ea067058
RUN apt-get -o Acquire::Retries=3 update && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends build-essential binutils pkg-config clang libclang-dev libasound2-dev libflac14 libgstreamer1.0-dev libgstreamer-plugins-base1.0-dev liblilv-dev libpipewire-0.3-dev libpulse-dev

ENV HOME=/tmp/home CARGO_HOME=/tmp/cargo CARGO_NET_OFFLINE=true CARGO_BUILD_JOBS=4
CMD set -eu; umask 022; \
    root=/tmp/tidal-extreme-0.6.0-rc.6-rust-source; \
    mkdir -m 700 "$HOME" "$CARGO_HOME" "$root"; \
    cp -R /input/. "$root/"; cd "$root"; \
    bash native-build.sh /tmp/native-out; \
    cd /tmp/native-out; cp librust_audio_core.so srova-native-flac-worker PCM_ABI /output/
