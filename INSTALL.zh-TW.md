# Extreme Beta 1 安裝指南

[English](INSTALL.md) · [繁體中文首頁](README.zh-TW.md)

這是給 **Debian 13 amd64 專用機**的試裝版。要先安裝 Debian，Extreme 才能在本機建立 RAM 開機環境。沒有可直接燒錄的 Extreme 映像。先保留原 Debian 當預設開機項目。

本頁只適用於預發行版 `v0.7.0-preview.1`。安裝時一律用驗包後取得的 Beta 1 腳本、文件和鎖檔（17 個 wheel）。不可換用 Git 的 0.7.0 候選版檔案。單次試開後可按[試播與停止](README.zh-TW.md#試播與停止)核對結果。

## 先確認手邊的設備

- 已測播放的組合是 N4505 NUC、HS02、D90SE。這份從乾淨系統開始的安裝流程只做過離線組裝，還沒實測冷開、斷電後登入或回退。
- 不限 CPU 型號。L3 驅動要求 Intel `8086:4ded` rev 01、`0000:00:14.0`、根埠 5 直連，及符合兩份描述元的 `152a:8750` rev 0188。其他硬體先做唯讀盤點。若不符，請停在這一步。不要為了試裝先清掉自己的電腦。
- 有線網路、固定或保留租約的區網 IPv4。準備前至少 22 GiB 可用磁碟空間。RAM 需求隨已裝系統而變，工具另行檢查。限實體機，Secure Boot 開啟或狀態不明時會停止。
- **獨占 USB DAC，數位音量固定 100%。** 試播前確認能用 DAC、前級或擴大機控制聆聽音量。不要調高音量或解除靜音來做安裝測試。

## 自己先做的事

1. 備份資料，確認救援方式。從 [Debian](https://www.debian.org/distrib/netinst) 取得 Debian 13 amd64 netinst，[驗證映像](https://www.debian.org/CD/verify) 後製作[開機隨身碟](https://www.debian.org/releases/trixie/amd64/ch04s03.en.html)。寫入會清除隨身碟資料。
2. 從 USB 開機，核對要安裝的內碟型號與容量。使用 eMMC、SATA 或 NVMe 上的普通 ext4 根分割區，`/boot` 和根目錄同分割區，EFI 可獨立。不要用 LVM、RAID、全碟加密或獨立 `/boot`。裝 GRUB、SSH server 和標準系統工具，略過桌面。
3. 拔掉 USB，確認能回 Debian。保留螢幕、鍵盤與救援 USB。設定一般使用者的 sudo 和 SSH 公鑰登入，驗證區網登入及校時。不要貼出私鑰、密碼、帳號資料或完整日誌。

## 交給 Codex 的話

> 只處理我指定的 Debian 專用機。請先核對發行檔案和摘要，讀完這份指南、套件內 reference-host/README.md 和 debian13.md。先唯讀列出 CPU 拓撲、USB 控制器、實際接孔、DAC、內碟、分割區、可用空間及原 Debian 回退方式。缺件或不相容就列出原因，不繞過檢查。安裝相依套件、寫入主機、重開及試播前分階段等我確認。先試開一次、確認能回 Debian，不直接設永久預設。不要改音量或靜音。

## 下載和驗包

在 [Beta 1](https://github.com/ga815647/tidal-extreme-public/releases/tag/v0.7.0-preview.1) 的 Assets 下載下列 tar。GitHub 自動產生的 Source code 壓縮檔對應當時的標籤，不含安裝套件。播放器、播放器來源與 L3 來源都在安裝 tar 內，核心來源另附。

在有 Python 3.13 的 Debian 13 以一般帳號執行，當前目錄需有下載檔。以下只核對檔案及解開內容。

```sh
set -eu
FILE=extreme-0.7.0-preview.1-debian13-amd64.tar
printf '%s  %s\n' c95faceec3dc5a1c2e673b46f34141f8356550342c2f51c52e997ce683b93bf2 "$FILE" | sha256sum -c -
WORK=$(mktemp -d)
tar -xf "$FILE" -C "$WORK"
KIT="$WORK/kit"
KIT_PIN=de5edf7bb979c95ec79fadb9af61024a2485cad5a611cdbb026192c0565556b5
PIN=33fad0e86be0a88a3d9ff798221472682a67bdc95997a7c1e9953b833b06a351
P="$KIT/public"
H=packaging/extreme/reference-host
cd "$KIT"
test "$(sha256sum SHA256SUMS | cut -d' ' -f1)" = "$KIT_PIN"
sha256sum --strict --quiet -c SHA256SUMS
python3 -IB "$H/build.py" --verify "$KIT_PIN"
D=$(mktemp -d)
S="$D/stage"
python3 -IB .agents/skills/tidal-extreme-tuning/scripts/debian13.py "$P" --sha256 "$PIN" --prepare "$S"
SRC="$S/source"
REV=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["player_revision"])' "$P/RELEASE.json")
APP="$S/nuc-candidate-$(printf %.7s "$REV")"
test "$REV" = 6c8fc616fb40a036876a514dd594325a97222177
test "$(cat "$APP/REVISION")" = "$REV"
(cd "$APP" && sha256sum --strict --quiet -c SHA256SUMS)
(cd "$SRC" && sha256sum --strict --quiet -c SHA256SUMS)
printf '%s\n' "$KIT/$H/README.md" "$SRC/.agents/skills/tidal-extreme-tuning/references/debian13.md"
```

## 從驗包到試開

1. 讀取上面印出的兩份文件。第一份控制主機安裝及回退。第二份第 1 至 2 節用於盤點，第 3 節的解包已在上面完成。清單中的 `boot_ready=false` 代表單獨播放器尚不能開機。上面的 `debian13.py --prepare` 只解包，**主機端的 `target.py --prepare` 會寫入系統**。
2. 依第二份第 4 節和第一份的相依清單試算安裝，確認後才變更。需連線至 Debian 套件庫及 Python 套件來源，或自備已驗證的離線材料。依鎖檔產生 17 個 wheel，令 `WHEELS="$D/wheels"`，依第一份產生清單、記錄可信的 `WHEEL_PIN`。用受保護、只有管理員可寫的目錄存放已驗過的 kit 和 wheels，更新兩個路徑，在執行 sudo 之前再次驗證內容和摘要。
3. 依第一份填入實際的 `ADMIN` 和 `LAN`。先執行不帶 `--prepare` 的 `target.py`。預設 CPU 0 播放、CPU 1 處理其他工作。四個實體核可試 `--audio-cpu 3 --work-cpus 0-2`，兩組不得共用實體核。
4. 核對盤點結果和原機備份後，依第一份準備候選檔案，現場從 GRUB 單次試開。不要另裝第二份播放器。試開不會自動啟動播放器。依第一份核對 RAM 根、SSH、服務及磁碟，再依第二份第 7 節驗證播放、停止歸還和重開。回到原 Debian 確認能復原，再評估永久安裝。若中斷，先查清楚已建立的檔案和服務，勿直接重跑。

## 手機控制

手機連同一個區網，開啟 `http://主機的區網IPv4:8081/`，使用自己的 TIDAL 訂閱。Android Chrome 從播放器「設定 → 安裝 Extreme」進入[手機安裝頁](https://extreme-remote.ga815647.chatgpt.site/)。iPhone 在 Safari 開啟區網播放器，選「分享 → 加入主畫面」。裝到手機的是遙控器，播放由主機負責。只在可信區網使用，不要轉送 8081 到網際網路。

## 自行重建核心及 L3

一般試裝可略過。先依核心來源的 README 編譯，保留原始樹和輸出目錄。在同一個 Bash 保留已匯出的 `KDIR`，執行 `export LOCALVERSION=-nuc-rt-cpucross`，再切到播放器來源根目錄依 `REBUILD.md` 的 L3 章節編譯。自己重建的檔案不會沿用發行簽章及摘要，不能直接替換已驗證的配對。
