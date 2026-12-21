# TIDAL Extreme

[繁體中文](README.md) · English

I built Extreme to play TIDAL on a dedicated Linux computer. Sound quality is my priority. Once I’ve picked an album, pressed Play and put my phone down, I keep coming back to one question.

**What is the computer still doing while the music plays? How much of it has to happen right now?**

My NUC decodes the whole track into memory before the first note. It then sends audio to the USB DAC one packet at a time. That takes more RAM and can delay the first note. In return, the music can play without waiting for another download or for the decoder to catch up.

On my D90SE, I preferred the sound with just one packet in flight. My [design notes](docs/PLAYBACK-DESIGN.md) cover the trade-offs and what I couldn’t tell from measurements.

## What to expect after pressing Play

The NUC usually downloads the full track first. The controls are in Traditional Chinese. The mini player and Now Playing show **下載中 37%** (download progress) and **解碼中** (decoding). A cached track may go straight to **讀取中** (reading locally). Decoding preserves the original sample rate, so a 44.1 kHz FLAC track still plays at 44.1 kHz.

## Choose what plays next

Start a track. To let it finish, tap **⋯** beside another song and choose **下一首播放** (Play next) or **加到佇列末尾** (Add to end of queue). Choosing either action from the **⋯** menu at the top of an album, playlist or Mix adds the whole set in order, including duplicates and slots for unavailable tracks. The playlist menu still adds the entire playlist when a search shows only some of its songs.

If the song is already in **接下來** (Up next), look for **⋯** on its row. Only upcoming tracks you can move have this menu. It shows the actions available for that row, such as **下一首播放** or **移到佇列末尾** (Move to end of queue). A move affects only the occurrence you selected. Tapping the title directly starts that song.

If Repeat one is on, the current song will keep playing on repeat. During a track change, wait for the new selection before using Play next. If the queue changed or the result is uncertain, check **接下來** before deciding whether to try again. The remote won’t resubmit the edit automatically.

## Who this is for

**Hardware I’ve used for playback**　A dual-core Intel N4505 NUC with about 11.43 GiB of RAM visible to Linux, an HS02 and a D90SE. I haven’t tested an 8 GB system or established minimum requirements.

**0.7.0-preview.1 is an experimental reference build. Playback has been tested on the reference system within one RAM boot. Long-duration tests and cold boot from a clean install remain unverified. See the [current status](README.md#目前進度).** Source Pages requires an existing RAM boot environment, a matching real-time Linux kernel and L3 drivers. Switching players lasts only for the current boot. A reboot restores the original boot version. Read the [installation requirements](docs/INSTALL.md) and [rollback steps](docs/INSTALL.md#回退) first.

> **Extreme uses exclusive output at a fixed 100% digital volume.** Before pressing Play, make sure you can control listening volume on your DAC, preamp or amplifier.

Once the host is configured, open `http://<host-address>:8081/` on the same trusted local network and sign in with a TIDAL account that has playback access. Use your phone to choose music, see what’s up next, read lyrics or check the signal path. The NUC keeps playing the queue after you close the browser.

The technical guides below are in Traditional Chinese.

[Architecture](docs/ARCHITECTURE.md) · [Build provenance](RELEASE_PROVENANCE.md) · [Changelog](CHANGELOG.md) · [DAC compatibility report](.github/ISSUE_TEMPLATE/dac_compatibility.yml)

Extreme builds on SROVA and hiresTI Music Player. Thank you to the developers and contributors of both projects. This independent player is unaffiliated with TIDAL. Check the applicable [TIDAL terms of use](https://tidal.com/terms) before using it.

[License](LICENSE) · [Third-party notices](NOTICE.md)
