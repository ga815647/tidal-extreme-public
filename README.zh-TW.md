# Extreme

[English](README.md) · [量測數據](docs/MEASUREMENTS.md) · [交流討論](https://github.com/ga815647/tidal-extreme-public/discussions)

[![發行版](https://img.shields.io/github/v/release/ga815647/tidal-extreme-public?include_prereleases&label=release&color=146158)](https://github.com/ga815647/tidal-extreme-public/releases)
[![Debian 13 amd64](https://img.shields.io/badge/Debian-13%20amd64-A81D33?logo=debian&logoColor=white)](INSTALL.zh-TW.md)
[![USB Audio L3 1×1](https://img.shields.io/badge/USB%20Audio-L3%20%C2%B7%201%C3%971-315877)](docs/ENGINEERING.md)
[![播放器授權](https://img.shields.io/badge/license-GPL--3.0-435672)](LICENSE)

Extreme 是為 Debian 13 amd64 專用主機設計的實驗性 TIDAL 播放器。用手機選歌，主機先把整首 FLAC 解碼到 RAM，再逐包送往 USB DAC。這樣會多用記憶體，起播也可能稍慢，但當首開始播放後，就不必再等網路下載或解碼。

**只支援 TIDAL，需自備訂閱。** 不支援本機檔案、Spotify 或 Qobuz。遙控器首次依瀏覽器語言顯示，可在「設定 → 語言」切換繁體中文與 English，選擇會保存在這個瀏覽器。

**[安裝 Preview 2](INSTALL.zh-TW.md)** · [試播與停止](#試播與停止) · [播放架構](#播放架構) · [目前進度](#目前進度)

> **播放器獨占 USB DAC，數位音量固定 100%。** 試播前請確認能用 DAC、前級或擴大機控制聆聽音量。保留音量告知與 10 秒倒數，不調整音量或解除靜音。

## 安裝與重建

| 用途 | 版本與入口 |
| --- | --- |
| 在專用機試裝 | [Preview 2 `v0.7.0-preview.2`](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.2) 是預發行版。下載 Assets 中的 [Debian 安裝 tar](https://github.com/ga815647/tidal-extreme-public/releases/download/v0.7.0-preview.2/extreme-0.7.0-preview.2-debian13-amd64.tar)，按[安裝指南](INSTALL.zh-TW.md)操作。 |
| 從 Git 重建 | `main` 持續開發中。重現這次發行請選用標籤 `v0.7.0-preview.2`。依[重建步驟](REBUILD.md#starting-from-git)核對播放器與主機套件。已有整合式 RAM 主機可另讀[同次開機試用與回退](docs/INSTALL.md)。 |

**先唯讀核對硬體。** 參考機是雙核 Intel N4505 NUC、HS02 和 D90SE。L3 要求 Intel `8086:4ded` rev 01 位於 `0000:00:14.0`，高速根埠 5 直連，DAC 為 `152a:8750` rev 0188 且兩份設定描述元相符。只看 CPU 或 DAC 型號無法判定相容。先查[主機條件](INSTALL.zh-TW.md#先確認手邊的設備)和 [DAC 預檢](docs/DAC-PREFLIGHT.md)，不符或資料不足就停在盤點。參考機可見約 11.43 GiB RAM，8 GB 機器尚未驗證。

**試裝 Preview 2。** 備份後先裝 Debian，保留原預設開機項目和救援入口。依[下載和驗包](INSTALL.zh-TW.md#下載和驗包)核對 SHA-256 與播放器識別碼。安裝 tar 內有播放器、完整播放器來源和 L3 來源，核心來源另附。GitHub 自動產生的 Source code 壓縮檔不含安裝套件。

依驗包後的 **Preview 2 文件、腳本和鎖檔**準備 13 個 wheel，勿混用 Beta 1 的 17 個 wheel 或安裝工具。依[單次試開流程](INSTALL.zh-TW.md#從驗包到試開)核對 RAM 根、即時核心、配對驅動和服務。試開不會自動啟動播放器。驗包成功只說明檔案相符。

## 試播與停止

試開後，在播放器主機上另備已核對的同版來源。**Preview 2** 用驗包所得的 `$SRC` 目錄，或使用相同標籤的完整 Git 工作樹。重新登入後，以一般帳號進入該目錄，在同一個 shell 依序操作。

### 1. 找到正確的 PCM

按[手機設定](INSTALL.zh-TW.md#手機控制)登入自己的 TIDAL 訂閱帳號，核對版本、所選 DAC 和 L3 就緒狀態。先查看本機監聽位址及 ALSA 各播放子串流。

```sh
ss -ltn
tool=.agents/skills/tidal-extreme-tuning/scripts
sh "$tool/pcm-snapshot.sh"
```

比對 DAC、卡號和 PCM 裝置號。下文的 `hw:2,0` **只是範例**，代表 `card2/pcm0p`，請換成這次實際選取的 `alsa_device`。試播前目標應為 `closed`。若已被占用、裝置消失或無權讀取，先查明原因。

### 2. 播放已知格式的 FLAC

在遙控器點選一首已知原取樣率、16 或 24 位元的雙聲道 FLAC 開始播放。等下載、解碼完成並確認當首正確，再執行 `sh "$tool/pcm-snapshot.sh"`。目標子串流應顯示 `RUNNING`。核對持有者及 `hw_params` 的 `S32_LE`、雙聲道與原取樣率，例如 44.1 kHz 應讀到 `44100`。32 位元是傳輸容器，音源有效位深另看播放器。

**依版本選一段執行。** 兩支工具都從本機 `/status` 讀取 3 次，間隔 2 秒。取樣期間不要跳轉、換曲或重啟。參考主機請先執行 `LAN='本機監聽位址'`，引號內換成安裝時指定且剛核對過的 IPv4。若服務監聽預設的 `127.0.0.1:8081`，省略 `--host "$LAN"` 即可。

**Preview 2** 使用來源包內的腳本。

```sh
python3 -IB "$tool/playback-evidence.py" --host "$LAN" --device 'hw:2,0' --samples 3 --interval 2
```

查看 JSON 的 `samples` 和 `windows`。三筆都應是同一目標與世代、`codec=FLAC`、`actual=source-pages`、`completion_known=true`。確認來源和輸出取樣率、有效位深一致，`completed_frames` 逐次增加。兩段都要有 `device_checked=true` 和 `result=advancing`。**即使出現 `stalled`，這支腳本也會以 0 結束。**

**Preview 2** 可用[唯讀檢查工具](tools/verify_playback.py)直接判讀。只需 Python 標準函式庫，Beta 1 未附此工具。

```sh
python3 -IB tools/verify_playback.py --host "$LAN" --device 'hw:2,0'
```

`PASS advancing`（結束碼 0）表示播放器回報的裝置與指定值相符，同一 FLAC 播放目標、同一世代的 Source Pages 完成幀數連續兩段增加，來源與輸出取樣率和有效位深一致。`CHECK`（1）列出未通過的原因，`CHECK invalid_arguments`（2）請核對參數。

| 判讀結果 | 下一步 |
| --- | --- |
| `stalled`、`completion_unknown` | 幀數停滯或缺少完成證據。核對播放狀態和實際 PCM。 |
| `device_mismatch`、`target_changed`、`generation_changed` | 裝置不符或播放目標已變。重新核對當首和裝置。 |
| `session_unconfirmed`、`selection_pending` | 待機或仍在選曲。前一首的進度不能證明新曲已起播。 |
| `selection_error` | 選曲失敗，先查明原因。即使前一首的幀數仍在增加，也不能證明新曲已起播。 |
| `flac_required`、`native_lossless_unconfirmed` | 核對實際取得的音源是否為 FLAC，以及聲道、取樣率和有效位深。 |
| `sample_unavailable` | 查本機監聽位址、連接埠和存取權限。讀不到狀態就無法判定。 |

### 3. 停止播放並確認釋放

等選曲完成，在遙控器開啟「設定 → 進階音訊儲存」，點「**停止播放以調整容量**」並確認停播。停播後直接「返回設定」，不要修改或儲存容量。暫停仍會占用音訊記憶體。若按鈕未出現或停播結果不明，先返回查看播放狀態，勿連按。

再執行 `sh "$tool/pcm-snapshot.sh"`。確認**同一子串流**回到 `closed`，硬體參數也已釋放。讀不到裝置不算釋放。若仍占用或出現錯誤，依同版主機指南查明原因，勿強制卸載。

**短測通過**要同時核對實際 PCM 格式與運行狀態、兩段完成幀進度及停止釋放。實際出聲須由聽者或接收端另驗。短測無法證明全程無欠載、USB 佇列深度或長時間穩定性。詳見[試播和停止](.agents/skills/tidal-extreme-tuning/references/dac-compatibility.md#試播和停止)。[相容性回報](.github/ISSUE_TEMPLATE/dac_compatibility.yml)只填去識別化摘要，原始輸出留在本機。

## 目前進度

- **參考機實播**　先前曾在同一次 RAM 開機內試播 44.1、48、96、192 kHz，測過切歌、插播、追加、停止及回退。這些紀錄只適用於當時的配置。
- **待驗項目**　乾淨 Debian 13 安裝僅做過離線組裝和檢查。冷開機、播放、回退均待實機驗收。原候選版的 96 小時長測不能當作 Preview 2 整包通過。
- **候選版驗證**　[GitHub Actions](https://github.com/ga815647/tidal-extreme-public/actions/workflows/verify-public.yml) 依[驗證流程](.github/workflows/verify-public.yml)執行合成測試、重建並核對候選播放器執行包及主機套件，不會建立 Release 或試播。
- **Preview 2 重建**　驗包後在同一個 shell 執行 `cd "$SRC"`，保留原清單和 `vendor/`，再依 [Player](REBUILD.md#player) 核對 `$P/SHA256SUMS`。

[封裝紀錄](RELEASE_PROVENANCE.md) · [版本紀錄](CHANGELOG.md) · [參考主機](packaging/extreme/reference-host/) · [穩播服務](packaging/extreme/steady-freeze/) · [核心重建](packaging/extreme/kernel-source/README.md) · [L3 模組](REBUILD.md#l3-module-sources)

## 播放架構

![FLAC 經解碼、封存、映射後由 xHCI 讀取 PCM。綠線是音訊資料，藍色虛線是控制與完成事件，紫色點線是 DAC 的速率回授。](docs/images/l3-path.svg)

主機將交錯的雙聲道 PCM 封存在 RAM 的 `memfd` 中。以 44.1 kHz、每聲道 32 位元容器計，四分鐘約占 80.75 MiB。Source Pages 讓 xHCI 透過 DMA 讀取已映射的原始樣本頁。

L3 的 **1×1** 限制 USB OUT 同時最多一筆在途傳輸，每筆一包。IN 另有一個 4 B 回授槽，兩個端點各自在完成時補上下一筆。主機端佇列深度無法推算 DAC 緩衝水位或端到端延遲。

- [工作階段與曲序](docs/ARCHITECTURE.md) · [播放服務](src/session_service.py) · [Rust 佇列](src_rust/playback_session/src/queue.rs)
- [FLAC 解碼](src_rust/native_flac_worker/main.rs) · [ALSA 綁定與完成位置](src_rust/rust_audio_core/src/pcm_direct.rs) · [L3 驅動](drivers/l3/)
- [映射窗、TD 發布與 Q16 回授](docs/ENGINEERING.md) · [設計取捨與量測限制](docs/PLAYBACK-DESIGN.md)
- 圖解　[工作分配](docs/images/playback-paths.png) · [RAM 與儲存](docs/images/ram-play.png) · [CPU 與樣本頁](docs/images/source-pages.png) · [USB 佇列](docs/images/usb-queue.png)

## 排好接下來的歌

在可信區網以瀏覽器開啟 `http://<主機位址>:8081/`，不要將連接埠轉送到網際網路。[繁體中文遙控器](src/ui_web/next/)可選歌、查看歌詞和訊號路徑。首次起播常會顯示下載進度和「解碼中」，命中快取時可能直接顯示「讀取中」。關掉瀏覽器，主機仍會照佇列播放。[Android 安裝頁](https://extreme-remote.ga815647.chatgpt.site/) · [安裝頁原始碼](pages/)

- **加入曲目**　在歌曲旁的「⋯」選「下一首播放」或「加到佇列末尾」。專輯、歌單或 Mix 頁首的選單會加入整份曲目，保留曲序、重複曲和不可用的位置。搜尋只顯示部分歌曲時也一樣。
- **移動曲目**　在「接下來」點當首之後某一列的「⋯」，選「下一首播放」或「移到佇列末尾」。選單只列出可用的動作。即使同一首排了兩次，也只移動所選的那一列。直接點歌名會立即選播。
- **核對結果**　單曲循環會繼續重播當首。換曲期間先等選曲完成。看到「佇列已變更」或「結果尚未確認」時，先回讀曲序再決定是否重試，遙控器不會自動重送。

## 授權與使用範圍

Extreme 衍生自 [SROVA](https://github.com/srova-music/player)，後者源自 [hiresTI Music Player](https://github.com/yelanxin/hiresTI)。感謝兩個上游專案。Extreme 的實驗集中在整首解碼、Source Pages、分核與單槽 USB 驅動。播放器採 [GPLv3](LICENSE)，Linux 驅動採 [GPLv2](drivers/l3/COPYING)，其餘元件見[第三方聲明](NOTICE.md)及[個別授權](licenses/)。

本專案與 TIDAL 無隸屬或背書關係。[TIDAL 開發文件](https://developer.tidal.com/documentation/api-sdk/api-sdk-overview)指定第三方播放須使用官方 Player 模組。Extreme 使用自訂播放路徑，未確認另有授權。使用前請閱讀[服務條款](https://tidal.com/terms)並評估帳號及服務使用風險。套件不含音樂、帳號或訂閱。
