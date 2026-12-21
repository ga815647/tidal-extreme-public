# Extreme

**Beta 1 · `0.7.0-preview.1`**　[硬體與安裝](INSTALL.md) · [發行套件](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) · [L3 技術文件](docs/ENGINEERING.md) · [English](README.en.md)

Extreme 是用於 Debian 13 amd64 專用主機的實驗性 TIDAL 播放器。主機在起播前將整首音訊解碼至 RAM 並封存 PCM。播放期間，xHCI 控制器以 DMA 讀取已映射的原始樣本頁。這個設計增加記憶體需求和起播前的準備時間，讓當首的 USB 傳輸可以獨立於網路下載與解碼。

**播放器獨占 USB DAC，數位輸出固定為 100%。試播前須確認可透過 DAC、前級或擴大機控制實際音量。**

## 播放架構

![FLAC 播放路徑。藍色虛線為控制與完成事件，綠色實線為音訊資料，紫色點線為 DAC 的顯式速率回授。](docs/images/l3-path.svg)

以 44.1 kHz 雙聲道、每聲道 32 位元容器計算，四分鐘 PCM 占 84,672,000 B（約 80.75 MiB）。L3 的 **1×1** 則限制 USB OUT 同時最多一筆在途傳輸，每筆一包。IN 另有一個 4 B 回授槽。主機端佇列深度無法推算 DAC 緩衝水位或端到端延遲。

- [工作階段與曲序](docs/ARCHITECTURE.md) · [Python 播放服務](src/session_service.py) · [Rust 佇列](src_rust/playback_session/src/queue.rs)
- [FLAC 解碼](src_rust/native_flac_worker/main.rs) · [ALSA 綁定與完成位置](src_rust/rust_audio_core/src/pcm_direct.rs) · [L3 驅動](drivers/l3/)
- [映射窗、TD 發布與 Q16 回授](docs/ENGINEERING.md) · [設計背景與量測限制](docs/PLAYBACK-DESIGN.md)

## 目前進度

參考主機為雙核 Intel N4505 NUC、Debian 13 amd64、HS02 與 D90SE。L3 要求 Intel `8086:4ded` rev 01、`0000:00:14.0`、根埠 5 直連，以及符合描述元檢查的 `152a:8750` rev 0188。CPU 型號不足以判定相容性。安裝前先核對[設備條件](INSTALL.md#先確認手邊的設備)及 [DAC 預檢](docs/DAC-PREFLIGHT.md)。

| 項目 | 驗證範圍 |
| --- | --- |
| 參考機播放 | 同一次 RAM 開機內試播 44.1、48、96、192 kHz，測過切歌、插播、追加、停止與回退 |
| 長時間播放 | 驗證中，尚無完整結果 |
| 乾淨 Debian 13 安裝 | 已離線組裝與檢查，冷開機、播放與回退仍待實機驗證 |
| 離線重建 | Debian 13、Rust 1.93.1 重建的播放器執行套件 SHA-256 與發行值相符 |

## 安裝與重建

- **安裝參考主機**　依[安裝指南](INSTALL.md)下載 [Beta 1](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) 的 Debian tar。播放器、完整播放器來源與 L3 來源均在套件內，Linux 核心來源另附。GitHub 自動產生的標籤壓縮檔不含安裝套件。
- **離線重建發行版**　完成[下載和驗包](INSTALL.md#下載和驗包)後，在同一個 shell 執行 `cd "$SRC"`，再依 [Player](REBUILD.md#player) 重建並核對執行套件。保留原始校驗清單及 `vendor/`。
- **從 Git 編譯**　按 [Starting from Git](REBUILD.md#starting-from-git) 使用已驗證來源包中的 `vendor/` 編譯目前提交的原生元件。核心與 L3 分別依[核心來源說明](packaging/extreme/kernel-source/README.md)和[模組建置步驟](REBUILD.md#l3-module-sources)處理。

[參考主機套件](packaging/extreme/reference-host/) · [穩播服務](packaging/extreme/steady-freeze/) · [同次 RAM 開機試用與回退](docs/INSTALL.md) · [封裝紀錄](RELEASE_PROVENANCE.md) · [發行時說明](README.beta.md) · [版本紀錄](CHANGELOG.md)

## 排好接下來的歌

需自備可播放的 TIDAL 訂閱帳號。[網頁遙控器](src/ui_web/next/)在可信區網內操作，瀏覽器關閉後，主機仍管理佇列與播放。參閱[手機設定](INSTALL.md#手機控制)、[Android 安裝頁](https://extreme-remote.ga815647.chatgpt.site/)與[安裝頁原始碼](pages/)。

歌曲旁的「⋯」提供「下一首播放」與「加到佇列末尾」。在「接下來」移動已排入的歌曲，只改動選定的那一列。結果不明時先回讀曲序，避免重複加入。[完整佇列操作](README.beta.md#排好接下來的歌)

<details>
<summary>補充圖版　工作分配、儲存狀態、樣本頁與 USB 佇列</summary>

**圖 1　音源取得、解碼與輸出的工作分配**

![單機、雙機與整首預轉的工作分配](docs/images/playback-paths.png)

**圖 2　RAM Play 各階段的儲存裝置狀態**

![準備階段使用音樂快取，穩轉與穩播期間維持 eMMC 卸載](docs/images/ram-play.png)

**圖 3　參考主機的 CPU 分工與 Source Pages**

![CPU 0 處理送樣與回授，USB 控制器直接讀取預先映射的 PCM 頁](docs/images/source-pages.png)

**圖 4　USB OUT 滿佇列封包數**

![16×6、24×4、1×1 的主機端滿佇列分別為 96、96、1 包](docs/images/usb-queue.png)

</details>

## 授權與使用範圍

Extreme 衍生自 [SROVA](https://github.com/srova-music/player) 與 [hiresTI Music Player](https://github.com/yelanxin/hiresTI)。播放器採 [GPLv3](LICENSE)，Linux 驅動採 [GPLv2](drivers/l3/COPYING)，其餘元件見[第三方聲明](NOTICE.md)及[個別授權](licenses/)。

本專案與 TIDAL 無隸屬或背書關係。[TIDAL 開發文件](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview)指定第三方播放須使用官方 Player 模組。Extreme 使用自訂播放路徑，未確認另有授權。使用前請閱讀[服務條款](https://tidal.com/terms)並評估帳號及服務使用風險。套件不含音樂、帳號或訂閱。

## English

Extreme is an experimental, unofficial TIDAL player for a specific Debian 13 USB audio system. **Exclusive output is fixed at 100% digital volume.** Verify downstream volume control before playback. The custom playback path does not use TIDAL’s specified Player module. Separate authorization has not been verified.

[English overview and validation scope](README.en.md) · [Installation](INSTALL.md) · [Rebuild](REBUILD.md#starting-from-git)
