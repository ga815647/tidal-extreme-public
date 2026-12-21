# Extreme

**Beta 1**　[先看硬體和安裝步驟](INSTALL.md) · [下載主機套件與原始碼](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) · [Android 遙控器](https://extreme-remote.ga815647.chatgpt.site/)

我拿一台閒置的雙核 N4505 NUC 播 TIDAL，從 RAM Play 一路改到 Linux USB Audio 和 xHCI 驅動。

我的想法很簡單，播放時能少做一件事，就先把它拿掉。

- **RAM Play 與預轉**　先把整首 FLAC 放進 RAM，開播前轉好整首 PCM。轉檔期間也盡量避開其他工作，我叫它穩轉。
- **Source Pages**　開播前先做好 DMA 預映射，讓 USB 控制器直接讀原本那份 PCM，省掉反覆回填播放緩衝區的工作。
- **穩播**　CPU 0 主要處理音訊輸出和 USB 中斷，其他工作盡量交給 CPU 1。這台機器用 1×1，每次送一包音訊，同時只掛一筆音訊傳輸請求。

## 目前進度

這版只做 TIDAL，需要自己的訂閱帳號。手機是遙控器，音樂從主機的 USB 送到 DAC。

**手邊沒有 D90SE 或指定的 Intel USB 控制器，請先看硬體條件，不必急著重裝系統。**

| 項目 | 驗證範圍 |
| --- | --- |
| 參考設備 | Intel N4505 NUC、Debian 13 amd64、HS02、D90SE |
| 播放器 | 參考機已在同一次 RAM 開機內試播 44.1、48、96、192 kHz，測過切歌、插播、加入佇列末尾、停止與回退 |
| 長時間播放 | 驗證中，尚未公布完整結果 |
| 從乾淨 Debian 13 安裝 | 已做離線組裝與檢查，仍待實機驗證冷開機、播放與回退 |

其他 CPU 可以先檢查相容性。現有 L3 驅動對 USB 控制器、接孔及 DAC 有特定要求，同款 CPU 也不保證適用。

**播放器固定以 100% 數位音量獨占輸出到 USB DAC。** 試聽前請先確認能用 DAC、前級或擴大機控制實際音量。

## 原始碼與使用範圍

發行附件的安裝 tar 內有 `kit/public/*-public-source.tar.gz`，包含播放器、L3 驅動、手機入口、建置步驟及授權文件。Linux 核心來源另附。GitHub 的 Code 按鈕只會下載這個說明庫。

感謝 [SROVA](https://github.com/srova-music/player) 和 [hiresTI Music Player](https://github.com/yelanxin/hiresTI) 的原作者。播放器採 GPLv3，Linux 驅動採 GPLv2，其他元件見來源包的 `NOTICE.md` 及個別授權。

這是非官方實驗計畫，未獲 TIDAL 背書。[TIDAL 開發文件](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview) 指定第三方播放須使用官方 Player 模組。這版使用自訂播放路徑，未確認另有授權。請先閱讀[服務條款](https://tidal.com/terms)並評估帳號及服務使用風險。套件不含音樂、帳號或訂閱。

## English

Extreme is an experimental, unofficial Linux player for a specific USB audio setup. **Exclusive output is fixed at 100% digital volume.** Check downstream volume control before playback. The reference system uses a dual-core N4505 NUC, Debian 13 amd64, HS02 and D90SE. The USB controller, port and device descriptors must match. Cold boot and rollback from a clean installation have not been verified on hardware. Long-duration testing is in progress.

See the [installation guide](INSTALL.md) before changing a machine. The release tar includes the player and L3 sources under `kit/public/`. Kernel sources are a separate asset. The custom playback path does not use the official Player module specified in TIDAL’s developer documentation. No separate authorization has been verified.
