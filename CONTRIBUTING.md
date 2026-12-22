# Contributing to TIDAL Extreme

[English overview](README.md) · [繁體中文](README.zh-TW.md) · [Discussions](https://github.com/ga815647/tidal-extreme-public/discussions)

Ideas about the player, browser interface, Linux setup and measurement methods are welcome, even if you don't own the reference hardware. English and Traditional Chinese are both welcome.

## Where to post

- **Ideas and design questions** — [Discussions](https://github.com/ga815647/tidal-extreme-public/discussions). Describe the behaviour you want to change, the trade-off you expect and how you would check it.
- **Hardware results** — [English form](https://github.com/ga815647/tidal-extreme-public/issues/new?template=hardware.yml) · [繁體中文回報](https://github.com/ga815647/tidal-extreme-public/issues/new?template=dac_compatibility.yml). An unsuccessful preflight is useful. No installation is needed to report one.
- **Reproducible player problems** — [open an issue](https://github.com/ga815647/tidal-extreme-public/issues/new). Include the exact release or commit, the smallest steps, expected and observed behaviour, and whether you could stop playback and recover.

Keep raw traces, device dumps and snapshots local. Remove account details, tokens, cookies, private URLs, track information, addresses, hostnames, private paths and serial numbers. Do not attach music or login data.

## Reviewing or changing code

Start at the [source map](docs/ARCHITECTURE.en.md#source-map). Explain what changed and how you verified it. Label results as offline replay, guest test or physical hardware. Keep audible impressions separate from host counters. A release rebuild also needs the [pinned build inputs](REBUILD.md).

Two checks from the Git root use synthetic inputs and do not require a DAC or TIDAL account. Use Linux and Python 3.13 to match CI.

```sh
python3 -IB tools/test_build_public.py -v
python3 -IB tools/test_verify_playback.py -v
```

For driver changes, state how you handled short transfers, stale completions, feedback loss, stop and cleanup. Do not loosen the device checks just to get an untested setup through preflight. If you measured timing, give both event boundaries, sample size, tracing overhead and workload. [Example measurement notes](docs/MEASUREMENTS.md)
