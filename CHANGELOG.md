# TIDAL Extreme 版本紀錄

## 0.8.1 · 2026-12-26

- English and Traditional Chinese are available throughout the Rust remote, from the hardware volume warning to playback, queue, sorting and errors. Choose **Settings → Language**. Reload open tabs after upgrading.
- This is the final planned public release. Use the 0.8.1 installation archive with its matching checksums.
- 公開版封版於 0.8.1。遙控器的音量警示、播放、佇列、收藏、排序與錯誤提示均支援中英文。更新後請重新整理分頁，在「設定 → 語言」切換。

## 0.8.0 · 2026-12-26

- The Rust and WebAssembly remote loads versioned assets. Reload the page after updating. This version shipped with Traditional Chinese controls.
- Browse favorites by tab, sort each tab independently, and inspect the pending queue while a replacement loads.
- The L3 ready indicator stays in Settings and signal details. Warnings remain visible beside the DAC.
- This release retains the existing native audio engine and D90SE driver pairing. Clean installation, cold boot, recovery and a 96-hour playback run remain unverified for this build.

## 0.7.0-preview.2 · 2026-12-23

- Choose English or Traditional Chinese in Settings. The browser remembers the choice. The ready badge moves into Settings while warnings stay visible.
- 在「設定 → 語言」切換繁中或英文。右上角隱藏「L3 已就緒」，開機狀態保留在設定，異常仍提示。
- 以先前的 0.7.0 公開候選為基礎。此次介面更新沿用該候選的播放引擎與驅動，長測紀錄仍屬原版本。

### 0.7.0 候選版累積變更

- 播放來源限 TIDAL。保留歌曲電台、歌手電台、歌詞、佇列和快取。一般版只使用目前登入帳號的收藏。
- 統一使用區網網頁遙控器，舊首頁自動轉址，保留[手機安裝與回退](docs/INSTALL.md)。移除桌面介面、舊網頁用戶端、Spotify、Qobuz、本機與網路檔案庫、網路電台及 Last.fm 整合。
- 沿用 RAM 開機、整首 PCM 準備與 Source Pages 直送。乾淨主機安裝、冷開機、回退和 96 小時實機長測仍待驗收，先前預覽版時數不計入。

## 0.7.0-preview.1 — 2026-12-21

實驗性參考版，離線候選。這一版的實機播放、升級與回退仍待驗。

- 繁體中文遙控器會顯示下載進度、讀取和解碼狀態。可用「下一首播放」或「加到佇列末尾」安排單曲、專輯、歌單和 Mix。從「接下來」移動已排入的曲目時，只移動選定的那一列。[操作說明](README.zh-TW.md#排好接下來的歌)
- 搜尋同時顯示歌曲和歌單。刪除自建歌單與取消收藏別人的歌單分開確認。保留歌單曲序、重複曲和不可用的位置。
- 一般版只讀取目前 TIDAL 帳號的收藏。換帳後重新讀取，空庫與讀取失敗分開顯示。日常編輯先等 TIDAL 成功，再更新記憶體中的內容。
- 沿用整首 PCM 準備及 Source Pages 直送。提供[同次開機切換與回退](docs/INSTALL.md)、[離線重建說明](RELEASE_PROVENANCE.md)和[DAC 預檢](docs/DAC-PREFLIGHT.md)。

## 上游 SROVA 摘記

以下沿用上游的獨立版號與功能摘要。Extreme 的適用範圍請看[本版首頁](README.md)和[第三方聲明](NOTICE.md)。

## 2.1 (`2.1-1`) — 2026-10-22

Version 2.1 strengthens DAC availability, Spotify Connect integration,
Qobuz navigation and everyday interface reliability. It retains the
existing audio architecture and the permanent HTTP API port 8081.

### About Highlights

- Improved DAC hotplug recovery and selected-device availability.
- Hardened Spotify Connect/Soloist lifecycle and DAC ownership recovery.
- Improved Qobuz artist navigation and streaming-library presentation.
- Viewport-aware context menus and refined Spotify Settings.
- Enhanced About page with installed-version details and release highlights.
- Restored the Radio Stop control in Now Playing.

## 2.0 (`2.0-1`) — 2026-09-25

Version 2.0 adds Qobuz as a full online provider alongside TIDAL and expands
SROVA's provider-aware playback, navigation and recommendation model.

### About Highlights

- Full Qobuz integration alongside TIDAL.
- Optional Spotify Connect integration through Soloist.
- Provider-aware Radio, Infinite Play and Auto-Mix.
- Unified provider-aware search, discovery and navigation.
- Playback, DAC selection and interface refinements.

## 1.4 (`1.4-1`) — 2026-08-28

### Added

- SROVA Cast now includes the accepted SROVA Clock presentation in the player-side Cast display, with the final header spacing and playback-state presentation behaviour.

## 1.3 (`1.3-1`) — 2026-08-19

### Added

- Now Playing can open the matching TIDAL album when SROVA has a confident album identity.
