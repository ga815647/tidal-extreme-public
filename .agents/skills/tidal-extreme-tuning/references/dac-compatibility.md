# 從格式查到實際送樣

## 核對端點和播放條件

1. 依[主流程](../SKILL.md)列出 ALSA 卡與串流。卡號、`streamN` 編號、PCM 裝置號、USB Interface 和 Altset 各有不同用途。以當次實際接線、卡片、PCM 與 USB 路徑交叉核對。不要猜第一張卡或將 `stream0` 當成 PCM 0。
2. 確認該首實際取得的無損音源取樣率及位深。以雙聲道 FLAC 或 ALAC 的 16 或 24 個有效位元為例，參考 L3 需要原取樣率的 S32_LE。音源精度與傳輸容器分開核對。壓縮品質標籤、AAC 和無法確認的位深都不能作為無損通過證據。
3. 讀完整播放描述。44.1 kHz 若只出現在 S16_LE，另一個 Altset 只有 48 kHz 的 S32_LE，就不能組成 44.1 kHz 的 S32_LE。若 S32_LE 出現在別的介面或 Altset，端點仍可顯示 `match`，但參考 L3 必須是 Interface 1、Altset 1，且原始描述元也要符合。格式不合時保留失敗組合，不換裝置或偷偷轉檔。
4. `target=reference_id` 只是裝置識別、版本、速度與參數線索。依[主機條件](linux-host-tuning.md)核對控制器、驅動、實際授權及占用。缺驅動、無法識別已載入模組或讀不到完整端點時停止試播，按[快照欄位](../../../../docs/DAC-PREFLIGHT.md)記下已知不符或資料不足。

## 試播和停止

取得授權，確認可用硬體控制聆聽音量，依[主流程](../SKILL.md)保留原有提示、倒數和靜音狀態。用一首已知原生格式的曲目試播。開播後核對選中曲目、輸出裝置、硬體 PCM 狀態及持有者。只在短測窗口取樣，不在日常播放或長測期間持續查詢。

以下從來源根目錄執行。`hw:2,0` 僅為例子，須換成已核對的實際 `alsa_device`。工具只讀本機 `/status`，預設連線 `127.0.0.1:8081`。服務若綁定其他本機 IPv4，使用該機已確認的監聽位址與連接埠。

```sh
sh .agents/skills/tidal-extreme-tuning/scripts/pcm-snapshot.sh
python3 -B .agents/skills/tidal-extreme-tuning/scripts/playback-evidence.py --device 'hw:2,0' --samples 3 --interval 2
```

- **先查選曲。** `failed_selection` 或仍在等待另一首時，前一首的幀數不能拿來證明新曲成功。若有 `last_skip`，逐一核對跳過的曲目。確認同一目標與世代，期間沒有重啟、跳轉或換曲。
- **再查進度。** 目標 PCM 應處於 `RUNNING`，實際格式與音源相符。連續窗口須有 `device_checked=true` 和 `advancing`。兩筆均須確認 `prepared_output.actual=source-pages`、同一 `generation`、`completion_known=true` 且 `completed_frames` 增加。缺樣、停滯、代號變動或播放錯誤時，留下該次結果，另查實際路徑。暫停與待機不要求幀數增加。
- **另查聲音與穩定性。** 實際出聲需聽者或接收端證據。短窗幀差無法判定足速、零 XRUN 或 1×1。後者要有同一輸出端點的包數和在途深度證據。記下未驗項，再以支援的格式逐項測暫停續播、切歌、跨取樣率及自然曲尾。
- **停止並釋放。** 由播放器停止播放，再執行上方 PCM 快照，確認目標子串流已關閉。查不到裝置時不得當作已關閉。輸出錯誤、欠載、意外中斷或無法停止都列為故障，依[停止及回退](linux-host-tuning.md)處理。未驗證前不改為日用開機。

## 回報其他 DAC

用[相容性回報表](../../../../.github/ISSUE_TEMPLATE/dac_compatibility.yml)分列版本、主機與接線、測試階段、格式、預檢原因、送樣、聲音及停止結果。只有列舉結果也能回報。不公開原始狀態、序號、路徑、帳號、憑證、網路位址或曲目。
