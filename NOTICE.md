# TIDAL Extreme notices

Extreme 0.7.0-preview.2 (modified 2026-12-23) is a TIDAL-only prerelease. Changes include
whole-track PCM preparation, Source Pages output, session and queue handling,
an English and Traditional Chinese web remote, packaging and host compatibility checks.
The player is provided under GNU GPL version 3. See `LICENSE` for the full
text, including the disclaimer of warranty.

This independent project uses the TIDAL name to identify the service it
works with. It is not an official TIDAL product. Names and marks belong
to their respective owners. No subscription, account credentials, music
or right to redistribute service content is included. Use your own
authorized account and review the applicable [TIDAL terms](https://tidal.com/terms).
Review current terms, naming and redistribution requirements before publication.

## Upstream player

TIDAL Extreme incorporates work from SROVA, which derives from hiresTI Music
Player. Thanks to the developers and contributors of both projects.

- SROVA: https://github.com/srova-music/player
- Upstream project: hiresTI Music Player
- Upstream repository: https://github.com/yelanxin/hiresTI
- Upstream licence: GNU General Public License version 3

Copyright in retained upstream portions remains with the original hiresTI
authors and contributors. Copyright in SROVA-specific modifications remains
with the respective SROVA contributors.

The inclusion of an upstream project name in attribution, retained source
identifiers or compatibility paths does not imply endorsement by the upstream
project.

The inherited SROVA 2.0 source snapshot (Debian package `2.0-1`) identifies
`7e9d57aed0293aca85b2a707cf3843dde59bb2e5` as its release source commit.

The separate SROVA Remote Android and SROVA Cast projects are excluded.

## Components and notices

- The source archive includes the modified Linux USB host and audio driver
  sources under `drivers/l3/`. Changes include mapping prepared PCM pages,
  single-packet delivery and feedback handling. See the individual file
  headers and `drivers/l3/COPYING` (GNU GPL version 2).
- See `THIRD-PARTY-RUST.md` and `licenses/` for Rust dependency notices.
  The source archive also contains the vendored crates and their manifests.
- Hanken Grotesk is distributed under SIL Open Font License 1.1.
  See `src/ui_web/next/assets/HankenGrotesk-LICENSE.txt`.
- The Debian and Python dependency lists identify separately installed software.

## Spotify Soloist (retired)

The retired Spotify Soloist integration used an external Spotify endpoint
outside SROVA's native SOURCE 04 playback path. Spotify supplied the runtime.
The Spotify Soloist executable and downloaded Soloist archives are not
redistributed here. Private API material and runtime state are also excluded.

## QBZ Qobuz reference (retired)

The Qobuz integration has been removed. Its attribution and licence follow
for historical reference.

The Qobuz browser-service metadata extraction, catalog request/signing layer,
normalized catalog model mapping, CMAF delivery, parsing and cryptographic
implementation in `src/backend/qobuz.py`, `src/backend/qobuz_catalog.py` and
`src/backend/qobuz_cmaf.py` were adapted from the QBZ project at commit
`aa5690e4491507976b56a982025eb4b38ec8e064`:

- Repository: https://github.com/vicrodh/qbz
- Relevant upstream paths:
  `crates/qbz-qobuz/src/{auth,bundle,client,cmaf}.rs`,
  `crates/qbz-cmaf/src/{crypto,parser}.rs`, and
  `crates/qbz-models/src/types.rs`
- Licence: MIT

MIT License

Copyright (c) 2024 blitzkriegfc

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
