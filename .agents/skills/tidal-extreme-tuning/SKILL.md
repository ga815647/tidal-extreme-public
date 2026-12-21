---
name: tidal-extreme-tuning
description: 在 Linux 主機試裝或移轉 TIDAL Extreme、換 USB 埠或 DAC、判讀離線快照、查直送故障、驗收播放和回退時使用。依本機證據判斷能否試用參考 L3。
---

# TIDAL Extreme 主機安裝與調校

先核對目標主機、指定的 DAC、想試的原生格式及可中斷的範圍。只有離線資料時，用[快照範例](../../../docs/DAC-PREFLIGHT.md)判讀，停在離線結論。換主機不沿用別人的授權、開機設定或登入資料。

保留整份來源匯出的目錄結構。以下命令從來源根目錄執行，Python 工具只用 Python 3.10 以上的標準函式庫。只在持有 DAC 的 Linux 主機執行主機命令，盤點原文留在本機。

遇到乾淨主機安裝 public 版，先走[Debian 13 安裝、單次試開與救援](references/debian13.md)。用 `scripts/debian13.py` 驗證附件，只有指定 `--prepare` 才會建立新目錄。`boot_ready=false` 時尚需核對主機整合條件。沒有配對核心、RAM 映像及主機服務就列出缺項，保留 Debian，勿直接套用已整合主機的切換流程。

## 1. 先盤點，找出能回去的版本

```sh
sh .agents/skills/tidal-extreme-tuning/scripts/linux-host-preflight.sh
python3 -B .agents/skills/tidal-extreme-tuning/scripts/dac-check.py
```

- 讀 CPU 實體拓撲與可用核心、Linux 核心與架構、即時核心狀態、RAM 總量和餘量、根檔案系統、服務、USB 控制器與 IRQ。沒有 PID 時 CPU 限制屬於盤點程序。服務啟動後可用播放器 PID 作為第一個參數重查。
- 確認原開機項目、可工作的核心和配對模組、舊版執行目錄、設定與救援方式仍可用。記下實際版本、目前帳號、曲序、游標和停點，私密資料留在原機。沒有可用回退時維持唯讀。
- 依實際接線與裝置識別選定卡號及串流號。多台同型機要查清哪一台接在哪個埠。讀不到或辨識不清就停在「資料不足」。例如確認是卡 2、串流 0、24 位來源時執行下列命令。換成該機的數值。

```sh
python3 -B .agents/skills/tidal-extreme-tuning/scripts/dac-check.py --card 2 --stream 0 --bits 24 --pcm S32_LE
```

## 2. 決定可否安裝及試播

依[主機條件與回退](references/linux-host-tuning.md)核對同版安裝資料、記憶體、已載入的驅動及 USB 路徑。再依[格式與試播](references/dac-compatibility.md)查證播放器與 DAC 的原生格式。若待裝版尚未啟動，先確認有符合這台主機的完整成品和退路，試開後重新查證實載狀態。

| 手上有的證據 | 可以回報的結論 |
|---|---|
| 列得出串流，或 `inventory_only` 中有 `endpoint=match` | 看得到裝置或符合某個播放組合。仍要核對參考 L3 的指定介面、拓撲、裝置描述元與驅動。 |
| 有完整、當次的快照，`status=pending_playback` | 僅這組條件可安排試播。合成範例的結果只驗工具。 |
| `unsupported` 或 `unknown` | 前者列出已知不符的條件，後者補查缺少的證據。不得改送其他裝置、降低取樣率或捨棄位元。 |
| 同一曲目、裝置與輸出世代的完成幀持續增加 | 主機此次有送樣進度。實際出聲、足速、欠載及 1×1 各自記錄。 |

## 3. 試開、停止、復原

只在授權的維護時段，依[同版安裝與回退說明](../../../docs/INSTALL.md)用獨立目錄及單次開機試裝。缺對應成品、驅動或整合步驟時列出缺項，保留原版。有人接手時立即讓出控制。

**播放固定 100% 數位音量，獨占輸出至 DAC。** 先確認可以在硬體端控制聆聽音量，保留原有告知、10 秒倒數和確認程序。維持系統、DAC、前級、擴大機與喇叭的音量與靜音狀態。

依[試播步驟](references/dac-compatibility.md)先驗一首，再測暫停、切歌、跨率與自然曲尾。測後停止，核對 PCM 關閉和資源釋放，按[回退步驟](references/linux-host-tuning.md)收尾。只分享[去識別化的回報](../../../.github/ISSUE_TEMPLATE/dac_compatibility.yml)，列明已測、失敗、未驗和回退結果，不代為發布。
