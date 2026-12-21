# Extreme

**Beta 1**　[硬體與安裝](INSTALL.md) · [下載主機套件與原始碼](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) · [Android 遙控器](https://extreme-remote.ga815647.chatgpt.site/) · [English](README.en.md)

我拿一台閒置的雙核 N4505 NUC 播 TIDAL，從 RAM Play 一路改到 Linux USB Audio 和 xHCI 驅動。我的想法很簡單，播放時能少做一件事，就先把它拿掉。

手機負責選歌。NUC 先把整首 FLAC 放進記憶體，解成 PCM，再透過 USB 一包一包送到 DAC。這樣會多用一些記憶體，按下播放後，也可能要多等一下才聽到第一個音。

**播放器固定以 100% 數位音量獨占輸出到 USB DAC。** 試聽前請確認能用 DAC、前級或擴大機控制實際音量。

## 目前進度

這版只做 TIDAL，需自備訂閱帳號。請先核對[硬體條件](INSTALL.md#先確認手邊的設備)。現有 L3 驅動限定 Intel USB 控制器、接孔和 DAC 描述元，同款 CPU 也不保證適用。

| 項目 | 驗證範圍 |
| --- | --- |
| 參考設備 | Intel N4505 NUC、Debian 13 amd64、HS02、D90SE |
| 播放器 | 參考機已在同一次 RAM 開機內試播 44.1、48、96、192 kHz，測過切歌、插播、加入佇列末尾、停止與回退 |
| 長時間播放 | 驗證中，尚未公布完整結果 |
| 從乾淨 Debian 13 安裝 | 已做離線組裝與檢查，仍待實機驗證冷開機、播放與回退 |

## 原始碼與重建

| 想看什麼 | 從這裡開始 |
| --- | --- |
| 選歌到出聲 | [播放架構](docs/ARCHITECTURE.md) · [Python 播放服務](src/) · [Rust 解碼與輸出](src_rust/) |
| USB 送樣 | [L3 驅動](drivers/l3/) · [核心重建](packaging/extreme/kernel-source/README.md) |
| 手機操作 | [網頁遙控器](src/ui_web/next/) · [手機安裝頁](pages/) |
| 主機整合 | [Debian 13 主機套件](packaging/extreme/reference-host/) · [穩播服務](packaging/extreme/steady-freeze/) · [DAC 預檢](docs/DAC-PREFLIGHT.md) |

- **從 Git 編譯**　先從驗過的發行包取得 `vendor/`，再按[建置步驟](REBUILD.md#starting-from-git)編譯目前提交的原生元件。
- **離線重建 Beta 1**　按[下載和驗包](INSTALL.md#下載和驗包)解開安裝 tar，使用其中的完整來源包、原始校驗清單和相依套件，依[重建說明](REBUILD.md#player)操作。Linux 核心來源另附。

[發行時的說明](README.beta.md)和[封裝紀錄](RELEASE_PROVENANCE.md)保留當時的驗證範圍。已有整合好的 RAM 主機，可看[同次開機試用與回退](docs/INSTALL.md)。

## 排好接下來的歌

點歌曲旁的「⋯」，選「下一首播放」或「加到佇列末尾」。已經排好的歌可在「接下來」移動。結果不明時先核對曲序，避免重複加入。[完整操作說明](README.beta.md#排好接下來的歌)

## 四張圖看播放流程

<details>
<summary>圖 1　單機、雙機和整首預轉，哪台電腦負責抓歌與解碼？</summary>

![三種播放方式中，下載、解碼和 USB 輸出分別由哪台電腦負責](docs/images/playback-paths.png)

我用一台 NUC，在開播前解完整首歌。這張圖只比較工作分配，沒有比較三套設備的聽感。

</details>

<details>
<summary>圖 2　RAM Play、穩轉與穩播，什麼時候用到磁碟？</summary>

![準備階段讀寫音樂快取，穩轉與穩播期間維持 eMMC 卸載](docs/images/ram-play.png)

在這台參考機上，音樂快取的讀寫集中在準備階段。開播後如果先抓下一首，先放在 RAM 裡。

</details>

<details>
<summary>圖 3　Source Pages 怎麼把 PCM 送到 DAC？</summary>

![USB 控制器直接讀取預先映射的 PCM 記憶體頁，CPU 0 安排下一包並處理 DAC 回授](docs/images/source-pages.png)

開播前先做好 DMA 映射，讓 USB 控制器直接讀原本那份 PCM。CPU 0 處理 USB 送樣和回授，轉檔、下載和遙控操作盡量交給 CPU 1。

</details>

<details>
<summary>圖 4　每次只送一包，USB 佇列還剩幾包？</summary>

![第一筆 USB 傳輸請求完成、下一筆尚未提交時，16×6、24×4、1×1 分別剩下 80、72、0 包](docs/images/usb-queue.png)

參考機用 1×1，每筆音訊輸出請求只帶一包，同時最多一筆在途。圖中計算主機端排隊的封包數，DAC 內部緩衝水位沒有量測。

</details>

[播放設計與量測限制](docs/PLAYBACK-DESIGN.md) · [版本紀錄](CHANGELOG.md)

## 授權與使用範圍

感謝 [SROVA](https://github.com/srova-music/player) 和 [hiresTI Music Player](https://github.com/yelanxin/hiresTI) 的原作者。播放器採 [GPLv3](LICENSE)，Linux 驅動採 [GPLv2](drivers/l3/COPYING)，其他元件見[第三方聲明](NOTICE.md)及[個別授權](licenses/)。

這是非官方實驗計畫，未獲 TIDAL 背書。[TIDAL 開發文件](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview) 指定第三方播放須使用官方 Player 模組。這版使用自訂播放路徑，未確認另有授權。請先閱讀[服務條款](https://tidal.com/terms)並評估帳號及服務使用風險。套件不含音樂、帳號或訂閱。

## English

Extreme is an experimental, unofficial Linux player for a specific USB audio setup. **Exclusive output is fixed at 100% digital volume.** Check downstream volume control before playback. The reference system uses a dual-core N4505 NUC, Debian 13 amd64, HS02 and D90SE. The USB controller, port and device descriptors must match. Cold boot and rollback from a clean installation have not been verified on hardware. Long-duration testing is in progress.

Read the [English overview](README.en.md), [installation guide](INSTALL.md) and [build instructions](REBUILD.md). The custom playback path does not use the official Player module specified in TIDAL’s developer documentation. No separate authorization has been verified.
