# Extreme 0.7.0-preview.1 成品與重建

以下保留封裝時的驗證紀錄，後續試播結果見[目前進度](README.md#目前進度)。依[安裝指南](docs/INSTALL.md)核對套件 `kit/public/` 中的四份檔案。只有手上的成品能用該份校驗值與驗證結果，重新封裝後須重新比對。

| 附件 | 用途 |
| --- | --- |
| `RELEASE.json` | `version` 與 `edition` 辨識版本，`runtime` 和 `source` 給出兩個檔名，另列平台、輸出、原生元件及 PCM ABI 的 SHA-256 |
| `extreme-0.7.0-preview.1-<edition>.tar.gz` | 播放器、原生音訊核心、FLAC worker、PCM ABI、版本與授權檔 |
| `extreme-0.7.0-preview.1-<edition>-source.tar.gz` | 對應原始碼、離線 Rust 依賴、驅動來源、重建步驟、主機安裝與調校 Skill、DAC 預檢與回報表、靜態手機入口 |
| `SHA256SUMS` | 同一目錄前三份檔案的 SHA-256 |

兩包各有內層 `SHA256SUMS` 與相同的 `RELEASE.json`。同版號重新封裝時，請以 `source_revision` 辨認封裝所用的 Git 提交，來源包不帶 Git 歷史。`player_revision` 由執行內容的校驗清單和版本資料算出，與執行包的 `REVISION` 相同，前七碼用於 `nuc-candidate-<前七碼>` 目錄名。切換用完整的 `player_revision`。

## 原生元件的來源

佇列的插播與追加需要本批音訊核心。封裝時會先核對以下三組資料。

- `rust_source_sha256` 是建置時四個 Rust 元件的完整檔案清單摘要。依 Git 路徑排序，每列為檔案 SHA-256、兩個空格、相對路徑和 LF，再取整份清單的 SHA-256。這份摘要含整合測試。分發時省略這些測試，請用來源包內的 `SHA256SUMS` 驗證實際收到的檔案。
- 離線供應包的 SHA-256 固定。Cargo 清單、鎖檔、設定與建置腳本須與供應包逐位元組相符。`native_build_script_sha256` 另核對 `native-build.sh`。
- `native_audio_core_sha256`、`native_flac_worker_sha256`、`pcm_abi_sha256` 分別核對音訊核心、FLAC worker 和 `PCM_ABI`。重建也會核對這三份輸出。

## 從乾淨來源重建

解開同批來源包，在新環境依根目錄的 `REBUILD.md` 準備 Debian 13 amd64、Rust 1.93.1、Python 3.13 和建置相依套件。內含四個 Rust 元件、Cargo 鎖檔、221 個相依套件及授權聲明。先核對內層清單，再按文件指定的工作目錄離線執行 `native-build.sh` 與 `rebuild.py`。編譯路徑也會影響原生元件。重建後比對執行包整檔的 SHA-256，不符就保留差異，核對工具鏈、路徑、原生元件和建置紀錄。

## 核心與驅動

來源包的 `drivers/l3/` 含 77 份驅動來源及 `COPYING`，已套用本版修改。重建須另外提供同一個 `7.3.4-nuc-rt-cpucross` 的配置、產生過的標頭、`Module.symvers`、完整 `vmlinux`、GCC 14 和 pahole。先建 xHCI，取其四個 `hs_linux_` 匯出符號再建 USB Audio。指令見 `REBUILD.md`。

| 參考機實載模組 | GNU Build ID | 離線重建的未簽章 .ko SHA-256 |
|---|---|---|
| `xhci_hcd` | `73be7d31217355836e63c4ebf5085c8d779acad9` | `47ce08fc2d352bf7d61065e4470bb33a4c09346a8510b791edadb5c0dc053b10` |
| `snd_usb_audio` | `a2043fb6fc5b79600166035a5445694983c87ac2` | `198e858c849ee31d3ff517af5f04e5b310e6e44750a1b5d3f343d7a5643c33fb` |

右欄來自固定建置環境下的未簽章輸出。兩者的 Build ID 和參考配對相符，未安裝或載入。實機還要核對核心 ABI、模組簽章與實載配對。核心、建置樹、已簽章模組、簽章金鑰、RAM 開機映像及主機整合服務均須另備。

## 驗證範圍

- **先前實機**　N4505、HS02、D90SE 上的送樣觀察與限制見[播放設計](docs/PLAYBACK-DESIGN.md)。這次預覽版尚未實播驗收。
- **離線與虛擬環境**　封裝、相依元件、合成帳號、瀏覽器與 DAC 快照只驗對應的軟體行為。解壓 ZIP、讀取虛擬裝置描述或在虛擬機啟動程式，都不能證明實體 USB 送樣。參考 L3 會拒絕偵測到的虛擬機環境。
- **待驗**　本版在實機上的安裝、播放、升級、回退與長時間穩定性，以及其他主機和 DAC 的相容性。送樣、出聲和聽感應分別記錄。

[版本紀錄](CHANGELOG.md) · [授權](LICENSE) · [第三方聲明與使用條件](NOTICE.md)
