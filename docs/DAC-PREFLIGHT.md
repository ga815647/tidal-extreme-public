# USB DAC 離線預檢

[English hardware checklist](COMPATIBILITY.md)

[主機安裝與調校 Skill](../.agents/skills/tidal-extreme-tuning/SKILL.md)的 `dac-check.py` 列出裝置，`tools/dac_preflight.py` 用去識別化的快照判斷指定格式是否符合參考 L3 的靜態條件。後者只讀指定的本機檔案，沒有採集、安裝、開啟 PCM、播放或上傳功能。它信任提供的證據，無法識別過期或虛假的旗標。主機、版本、核心、驅動、埠或 DAC 有變動就重新查證。

## 用合成資料重跑

將下列範例存成 UTF-8 的 `snapshot.json`，放在來源根目錄。範例只為示範判斷，省略了實體裝置的其他資訊。不要把這些旗標當成另一台機器的證據。

```json
{
  "host": {"kernel_match": true, "loaded_pair_match": true},
  "devices": [{
    "id": "dac-1",
    "stream": "Playback:\n  Interface 1\n    Altset 1\n    Format: S32_LE\n    Channels: 2\n    Rates: 48000, 192000\n    Bits: 32\n    Altset 2\n    Format: S16_LE\n    Channels: 2\n    Rates: 44100\nCapture:\n  Interface 2\n    Altset 1\n    Format: S32_LE\n    Channels: 2\n    Rates: 44100\n",
    "driver_target_match": true, "usb_path_match": true,
    "permitted": true, "busy": false
  }],
  "requests": [
    {"rate": 44100, "channels": 2, "pcm": "S32_LE", "source_bits": 24, "player_format_match": true},
    {"rate": 48000, "channels": 2, "pcm": "S32_LE", "source_bits": 24, "player_format_match": true},
    {"rate": 192000, "channels": 2, "pcm": "S32_LE", "source_bits": 24, "player_format_match": null}
  ]
}
```

從來源根目錄執行，使用 Python 3.10 以上的標準函式庫。

```sh
python3 -B tools/dac_preflight.py --snapshot snapshot.json --device dac-1
```

| 結果 | 怎麼看 | 處理 |
|---|---|---|
| 44.1 kHz　格式不合 | `unsupported / no_playback_tuple` | 播放只列 S16_LE。錄音的 S32_LE 不可拿來補。保留原格式，停止本次試播。 |
| 48 kHz　可試 | `pending_playback / trial_required` | 靜態條件齊全，仍須確認主機可回退且授權試播。此為合成範例，沒有實播。 |
| 192 kHz　資訊不足 | `unknown / player_format_unknown` | 查證這一首的播放器原生輸出格式。 |
| 48 kHz　缺驅動 | 把 `loaded_pair_match` 改成 `false` 再跑，得 `unsupported / loaded_pair_mismatch` | 已確認缺少相配驅動，先找同版配對及可回退的整合方式。若只是讀不到，填 `null` 得 `unknown / loaded_pair_unknown`。 |

## 如何製作真實快照

先按[主機條件](../.agents/skills/tidal-extreme-tuning/references/linux-host-tuning.md)盤點當次開機和實際接線。檢核旗標使用 JSON 布林值。符合填 `true`，已證實不符填 `false`，無法證明填 `null` 或省略。字串、數字都不作布林證據。占用旗標 `busy` 為 `true` 就要等原持有者釋放。

| 欄位 | 要有的證據 |
|---|---|
| `host.kernel_match` | 實際執行的核心版本、架構、即時核心與目標核心 ABI 相符。 |
| `host.loaded_pair_match` | 已載入的 `xhci_hcd` 與 `snd_usb_audio` 兩個 GNU build ID 都與核驗過的同批目標相符。只有磁碟檔、模組名稱或參數不夠。 |
| `devices[].id`、`stream` | 每個目標給唯一的本次代號 `dac-1` 等。按卡和 PCM 核對目標 `/proc/asound/cardN/streamM`，移除識別標頭，保留完整 Playback、Capture、Interface、Altset、Format、Channels、Rates 與已有的 Bits。勿合併不同串流。 |
| `driver_target_match` | 實載驅動的目標與選定的實體 DAC、版本、原始裝置描述元及啟用條件相符。參考 D90SE 是 `152a:8750`、修訂 `0188`。型號相同仍需辨識正確的實體裝置。 |
| `usb_path_match` | 逐項確認下方控制器、拓撲、兩份配置描述元、端點和 DMA 條件。各格式的證據不同時分開建快照。 |
| `permitted`、`busy` | 服務實際執行身分對目標 PCM 的權限、ACL、服務限制及同時點子串流持有狀態。讀不到不代表閒置。 |
| `requests[].player_format_match` | 該版播放器可以原取樣率、雙聲道、全部有效位元準備這首的 PCM，沒有重取樣、混音或降位。逐項確認來源和輸出。 |

參考 L3 的原生控制器為 Intel `0000:00:14.0`、`8086:4ded` rev 01。目標在高速根埠 5 第一層、480 Mb/s。須比對裝置和兩份原始配置描述元、授權及實際端點。Playback Interface 1、Altset 1 使用雙聲道 S32_LE，描述元為每聲道 4 位元組、32 有效位元。OUT 01 每 125 µs 一次，最大 776 B。明示回授 IN 81 每 1 ms 一次，固定 4 B。另查控制器與驅動要求的 DMA 一致性及 IOMMU domain。相同 CPU、IOMMU 群組、相符模組加上格式宣告都不足以證明這條路徑。實際映射、綁定和出幀仍要另驗。

## 輸入與結果

`host` 必須是物件，`devices` 為陣列，`requests` 為非空陣列。每筆請求填正整數 `rate`（Hz，至多 1,536,000）、`channels`（至多 256）、`source_bits`（至多 64）及[工具](../tools/dac_preflight.py)可識別的 ALSA `pcm` 名稱。這些是檔案輸入範圍。本工具的無損試播篩選限 16 或 24 位來源、雙聲道 S32_LE、44100、48000、88200、96000、176400 或 192000 Hz。

- `endpoint` 獨立表示是否有某個完整播放組合容納來源。即使 `match`，若不是指定介面、Altset 或明列的 Bits 不符合參考 L3，仍會得到 `l3_altset_mismatch`。沒列 Bits 時須用原始描述元另查，無證據就把路徑旗標留空。
- `status` 與 `reason` 針對本次條件列出一個主要結論。處理後重建快照再跑。`unsupported` 僅限當次組合。`unknown` 表示還要查證。`pending_playback` 仍待[短測和停止](../.agents/skills/tidal-extreme-tuning/references/dac-compatibility.md)。
- `no_device`、`select_device` 要重新辨識目標。只有唯一一台且代號有效才可省略 `--device`。`outside_profile`、`bit_depth_loss` 要核對原生格式、聲道及容器。packed S24_3LE 不能當作 S32_LE。
- `no_playback_tuple` 要查同一組播放宣告。`stream_incomplete` 要補完整資料。連續速率範圍、截斷欄位或不明格式無法證明正例。工具無法察覺整段被省略的內容。
- `permission_denied`、`permission_unknown` 查服務身分與權限。`device_busy`、`busy_unknown` 查持有者。其他 `_mismatch` 和 `_unknown` 依上表補查，勿直接把旗標改成真。

結束碼 0 只表示成功產生結果。每筆依輸入順序回報四個請求值、端點、判斷、原因、`next_step` 和 `tuning_1x1="unverified"`。參數或資料錯誤、檔案無法讀取、重複 JSON 鍵等回傳 2 和固定提示。快照留在本機。對外只分享[去識別化摘要](../.github/ISSUE_TEMPLATE/dac_compatibility.yml)，不要放入帳號、序號、主機名、IP、路徑、曲目、權杖或網址。
