# 安裝與試用 Extreme 0.7.0-preview.2

**本版是送驗候選，尚未正式發佈。** 乾淨主機安裝、冷開機、回退和新一輪 96 小時長測均待驗收。可先[離線核對播放器及來源包](#核對成品)。

- **乾淨主機要裝 public 版**，請從[Debian 13 安裝、單次試開與救援](../.agents/skills/tidal-extreme-tuning/references/debian13.md)開始。先裝好 Debian 與 SSH，再驗包、備妥相依套件及獨立的候選目錄。實際開機另需匹配的核心、受信任的 L3 配對、RAM 映像和主機服務。
- **已整合的 RAM 主機要暫時換播放器**，請依下列步驟操作。

## 在已整合的 RAM 主機試用

只在**同一次 RAM 開機**內切換播放器。整機重開會回原開機版。保留原預設開機項目和救援入口。這一版沒有通用安裝程式，也不會替你建立開機環境。缺少下列條件時，仍可在另一台電腦[離線重建](../RELEASE_PROVENANCE.md)或做[合成 DAC 預檢](DAC-PREFLIGHT.md)。

## 先確認主機

- 參考機使用 Debian 13 amd64、Python 3.13、Intel N4505、HS02 和 D90SE。需要既有的 RAM 開機環境（根目錄為 `tmpfs`）、播放器服務、暫時切換工具，以及相容的設定、登入和儲存服務。這些主機元件、系統套件與 Python 套件須另備。依[系統清單](../packaging/extreme/apt-packages.txt)和[Python 版本清單](../packaging/python-bundle-requirements.lock)核對服務實際使用的環境。
- [AAC 播放](PLAYBACK-DESIGN.md)需要 Python GI、GStreamer 的 `faad`（`gstreamer1.0-plugins-bad`）和 `qtdemux`（`gstreamer1.0-plugins-good`）。在播放器的執行環境中，用 `gstreamer1.0-tools` 分別執行 `gst-inspect-1.0 faad` 和 `gst-inspect-1.0 qtdemux`。兩者都應顯示元件資訊。若缺少元件，先補齊再試用。只測過 FLAC 無法確認 AAC 可用。
- 核對 `7.3.4-nuc-rt-cpucross` 核心、ABI、已載入且簽章受信任的[配對驅動](../RELEASE_PROVENANCE.md#核心與驅動)，再用[主機安裝與調校 Skill](../.agents/skills/tidal-extreme-tuning/SKILL.md)確認控制器、USB 埠、DAC、播放格式與權限。離線編出的未簽章模組不能直接替換實載模組。
- 參考機的音訊 RAM 為 6 GiB、磁碟快取為 32 GiB。開機流程需要非零快取額度。單曲 PCM 上限 4 GiB、預映射上限 4096 MiB、服務與程序的鎖頁軟硬上限 4097 MiB。保留本機已驗值，勿照抄到其他主機。
- 使用有播放權限的 TIDAL 帳號與可信任的區域網路。服務只供區網遙控，請勿對外轉送連接埠。**獨占輸出固定為 100% 數位音量。** 試播前確認有 DAC、前級或擴大機可控制聆聽音量，維持既有音量和靜音狀態。看到告知時請讀完，等 10 秒倒數結束再確認。

## 核對成品

先從可信管道另取得版本和 `SHA256SUMS` 的整檔摘要，比對無誤後，在含 `RELEASE.json`、兩個壓縮檔和 `SHA256SUMS` 的同一目錄，以一般使用者執行下列命令。這段只解到新的暫存目錄，任何一步失敗就停下。

```sh
set -eu
sha256sum --strict -c SHA256SUMS
python3 -c 'import json; m=json.load(open("RELEASE.json")); print(m["edition"], m["version"], m["source_revision"], m["player_revision"])'
test "$(python3 -c 'import json; print(json.load(open("RELEASE.json"))["version"])')" = 0.7.0-preview.2
base=extreme-0.7.0-preview.2-$(python3 -c 'import json; print(json.load(open("RELEASE.json"))["edition"])')
work=$(mktemp -d)
tar -xzf "$base-source.tar.gz" -C "$work"
tar -xzf "$base.tar.gz" -C "$work"
rev=$(python3 -c 'import json; print(json.load(open("RELEASE.json"))["player_revision"])')
app="$work/nuc-candidate-$(printf %.7s "$rev")"
for root in "$work/$base-source" "$app"; do
    cmp RELEASE.json "$root/RELEASE.json"
    (cd "$root" && sha256sum --strict --quiet -c SHA256SUMS)
    test "$(cat "$root/version.txt")" = 0.7.0-preview.2
    test "$(cat "$root/src/version.txt")" = 0.7.0-preview.2
done
test "$(cat "$app/REVISION")" = "$rev"
printf '%s\n' "$app" "$rev"
```

`edition` 必須符合要試的版別。同版號可能有多個離線候選，請向可信來源核對 `source_revision` 和 `player_revision`。切換時使用上方最後印出的目錄與完整的 `player_revision`，勿混用其他批次的原生核心、介面或來源包。來源包的 `docs/` 如另附版本專用說明，須一併核對。

## 切換與驗證

1. 確認獲准中斷且無其他人操作。記下現行服務的完整識別碼、執行目錄、設定、帳號、曲序和停點，保留已驗原目錄及校驗清單。用播放器停止播放，等下載、寫入結束。確認 PCM 關閉、暫時掛載已卸載且無在途 I/O。
2. 依主機既有流程，將核對過的執行目錄完整複製至 RAM 候選目錄。保留目錄名、執行權限及包內的 `RELEASE.json`。新目錄須由 root 擁有，不用符號連結，服務帳號、群組及其他人不得寫入。若目標已存在就停下。從新目錄再驗一次 `sha256sum --strict -c SHA256SUMS`。
3. 交給主機既有的 `switch-app.py`，參數為新包完整的 `player_revision`。它在本次開機停止舊服務、核對儲存並切換，啟動失敗會嘗試還原。先在主機確認只有一個播放器服務，程序目錄、載入的原生元件及 `REVISION` 均相符。未登入時，版本與 USB 查詢會回覆 `409 login_required`。
4. 在同一區網打開 `http://<主機位址>:8081/`。登入 TIDAL 後，查 `/api/version` 確認版本為 `0.7.0-preview.2`，再查 `/api/system/usb-urb`，核對「設定」中的 DAC、本次開機及登入帳號。Android 可從「設定」的「安裝 Extreme」進入既有的[手機安裝頁](https://extreme-remote.ga815647.chatgpt.site/)。iOS 可在 Safari 用「分享」加入主畫面。手機入口與主機更新分開。來源包的 `pages/` 只含靜態檔，另架網站不會自動成為受信任的配對來源。
5. 「L3 已就緒」只代表開機檢查通過。依[試播與停止](../.agents/skills/tidal-extreme-tuning/references/dac-compatibility.md)確認同一曲目、裝置及世代的 `prepared_output.actual=source-pages`、`completion_known=true` 和 `completed_frames` 持續增加。另記實際出聲、暫停續播、切歌、自然接歌及停止釋放結果。其他 DAC 可用[回報表](../.github/ISSUE_TEMPLATE/dac_compatibility.yml)填去識別化摘要。

## 核對佇列

本版目前只經離線測試。實機試播時，依[手機操作說明](../README.zh-TW.md#排好接下來的歌)，在兩首可播歌曲之間插入一首，再追加另一首。確認當首繼續播放、「接下來」的曲序正確，且關閉單曲循環時能自然接到插入的歌曲。若結果不明，先回讀佇列，勿連按或重送。

## 回退

1. 試用結束或驗證失敗時，保存最新狀態，依切換前的條件停播並核對資源釋放。若裝置仍忙碌或寫入未確認，維持停播，走[主機救援流程](../.agents/skills/tidal-extreme-tuning/references/linux-host-tuning.md)，勿強制卸載。
2. 同次開機用同一工具傳入**原版的完整識別碼**，核對實載目錄、原生元件、服務及版本。無法回切時，依本機救援程序從保留的開機項目恢復整組核心、模組、服務和播放器。
3. 重新載入遙控頁，核對原預設開機項目、帳號、曲序和停點。回切程式不保證還原試播前的佇列。比對停播前記下的插播、追加及重複曲位置，保留使用者較新的操作，不重送編輯或自動續播。
