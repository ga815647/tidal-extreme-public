# Extreme public 的 Debian 13 主機套件

從公開 Git 重建 Preview 2時，依根目錄 `REBUILD.md` 操作，程式會自動準備輸入、組裝及驗證套件。若已有同批四份 public 檔案，亦可在可信的離線工作目錄執行下列步驟。先從獨立來源取得 public 四件的 SHA256SUMS 整檔摘要，再將同版 kernel image、headers 與兩個已簽署模組放在獨立目錄。精確檔名與 SHA-256 固定於 build.py 的 PINS。套件不含簽署私鑰。已有完整套件時可直接從下方驗包開始。請勿散布安裝後產生的主機設定、登入資料或音樂快取。

```sh
H=packaging/extreme/reference-host
python3 -IB "$H/build.py" --inputs "$INPUTS" --public "$PUBLIC" --sha256 "$PIN" --output "$KIT"
```

記錄輸出摘要 `KIT_PIN`，以獨立管道提供給本機管理員。在目標機只讀驗證前先用外部工具比對摘要和逐檔清單，再執行套件中的程式。從可信的全新目錄操作，勿混入其他檔案。重建時可在已驗套件的根目錄同樣執行上方命令，指定其中的 inputs、public 和新的輸出位置。

```sh
set -eu
cd "$KIT"
test "$(sha256sum SHA256SUMS | cut -d' ' -f1)" = "$KIT_PIN"
sha256sum --strict --quiet -c SHA256SUMS
H=packaging/extreme/reference-host
python3 -IB "$H/build.py" --verify "$KIT_PIN"
```


## 專用機的準備條件

先照同批 public 來源包 `.agents/skills/tidal-extreme-tuning/references/debian13.md` 第 1 至 4 節準備。用 Debian 13 amd64 官方 netinst USB 安裝系統到內部磁碟，保留現場螢幕、鍵盤、原 Debian 開機項目和救援 USB。接有線 LAN，保留固定私人 IPv4。先在原 Debian 上實測一般 sudo 管理員以 SSH 公鑰登入及 sudo 成功。只授權在已確認的專用主機上執行變更。

- 限 Debian 13 amd64、systemd、GRUB、同一普通 ext4 根分割區的 `/boot`、`/usr`、`/etc`、`/var`、`/opt`、`/home`。可另有 EFI 分割區。只接受本機不可移除的 eMMC、SATA 或 NVMe，透過 UUID、分割區及母碟核對。磁碟編號改變時停下重查。Secure Boot 開啟或無法確認時停在盤點，不代為改韌體。加密、RAID、LVM、獨立 /boot、USB 系統碟、桌面、容器與虛擬機均不在本流程內。
- N4505 配 HS02、D90SE 是既有調校範例。CPU 型號不限，其他機器尚待實測。此配對驅動限原生 `0000:00:14.0` Intel `8086:4ded` rev 01、高速根埠 5 直連、唯一的 `152a:8750` rev 0188、雙份原始設定描述元、480 Mb/s 和正確 ALSA 路徑。另照 `docs/DAC-PREFLIGHT.md` 核對實體接線、隔離器、端點、DMA 及 IOMMU 條件。程式無法辨識透明隔離器，也不能從靜態資料證明可出幀。
- RAM 根上限為開機所見 MemTotal 扣 7 GiB，準備時需能容納目前 /usr、/etc 加 2 GiB。額外資料多時先另查各目錄及實際可用量。此預算按乾淨最小系統設計，沒有宣稱通用最小記憶體。RAM 環境停用 swap。初始音訊 RAM 6 GiB、PCM 4 GiB、鎖頁 4097 MiB。磁碟快取選用 8 GiB，準備前至少留 22 GiB，完成後至少 20 GiB，可容納初始快取並餘 12 GiB。播放器本身的磁碟 reserve 仍為 8 GiB。安裝其他內容或調高快取上限後要重新檢查餘裕。
- 僅在本機沿用原 Debian 的帳號、SSH 主機金鑰、機器識別、網路和服務設定。管理員需使用 `/home/帳號/.ssh/authorized_keys` 且屬於 sudo 群組。RAM 開機只帶入該家目錄中的授權公鑰。不要在家目錄放入隨開機執行的自訂設定。套件與 initramfs 不封裝這些登入資料。

## 只讀檢查到建立候選檔案

在目標 Debian 先確認必要系統套件。除 public 的 apt 清單和 binutils 外，需要 `busybox initramfs-tools kmod openssh-server sudo`、原 GRUB 工具、可校時的系統及實機網卡所需韌體。先確認 `apt-get -s install` 的方案，在已授權範圍內從受信任套件庫安裝。確認 `gst-inspect-1.0 faad` 和 `gst-inspect-1.0 qtdemux` 都成功。離線套件不含 Debian 套件庫及 Python wheels。由已驗證的 Debian 13 amd64、Python 3.13 建置環境依同批 `packaging/python-bundle-requirements.lock` 製作鎖檔列出的全部 wheel（Preview 2 為 13 個，Beta 1 為 17 個），用乾淨目錄保存。建置端執行下列指令，另行可信傳遞輸出的摘要 `WHEEL_PIN`。

```sh
set -eu
(cd "$WHEELS" && export LC_ALL=C && sha256sum *.whl > SHA256SUMS && sha256sum SHA256SUMS)
```

將套件與 wheel 目錄放在本機受保護的位置，先依開頭的 `--verify` 核對。填入管理帳號 `ADMIN`、本機保留的私網位址 `LAN`、兩個可信摘要和兩個目錄的絕對路徑。使用 sudo 是為讀取 GRUB、EFI、授權公鑰與系統資料夾。預設只作盤點，不會登錄服務或寫入開機設定。

```sh
set -eu
cd "$KIT"
H=packaging/extreme/reference-host
lscpu -e=CPU,CORE,SOCKET,NODE,ONLINE
grep Cpus_allowed_list /proc/self/status
cat /sys/devices/system/cpu/cpu*/topology/thread_siblings_list
set -- --kit-pin "$KIT_PIN" --admin "$ADMIN" --listen "$LAN" --wheels "$WHEELS" --wheel-pin "$WHEEL_PIN"
sudo python3 -IB "$H/target.py" "$@"
```

參考雙核預設 `--audio-cpu 0 --work-cpus 1`。若四個邏輯 CPU 均在線且各屬不同實體核心，可在同一 shell 執行下列兩行重新盤點。其他組合依本機選用，省略本段即保留預設。數字清單接受逗號和遞增範圍。音訊核與工作核不可共享實體核心，未使用的 SMT 兄弟執行緒仍可能被其他系統工作使用。

```sh
set -- "$@" --audio-cpu 2 --work-cpus 0-1,3
sudo python3 -IB "$H/target.py" "$@"
```

核對結果含正確原 Debian UUID、母碟、分割區、播放器 revision、CPU、管理員及 LAN。記錄該 UUID 為 `DEBIAN_UUID` 和完整播放器 revision 為 `REV`。只有全部相符、能救援、有變更授權時才繼續。保留所有暫存工作目錄在本機。下列動作須在同一 shell 沿用上次檢查的參數。

```sh
sudo python3 -IB "$H/target.py" "$@" --prepare
B=/boot/extreme-public
sudo sh -ec 'cd /boot/extreme-public && sha256sum --strict -c SHA256SUMS'
sudo cat "$B/trial.cfg" "$B/daily.cfg"
sudo lsinitramfs "$B/initrd" | grep -E 'local-bottom/extreme|xhci-hcd\.ko|snd-usb-audio\.ko'
```

產物只供本機。程式解出獨立核心，將兩個已簽章模組放入專屬 `/usr/lib/modules/7.3.4-nuc-rt-cpucross`，重新建立索引與專用 initramfs，解開比對兩份模組和 RAM 腳本。原 Debian 核心不變。headers 只作重建輸入保存。`/opt/tidal-extreme` 存在原位建立的 venv 與播放器。`/var/lib/extreme-host` 存 RAM 根所需單元、設定、快取及後續的登入檔。另建同名系統使用者與群組 `tidal-extreme`。不會啟動播放器、選擇下次開機或設定預設。中途失敗保留現況，逐項檢查及清理，勿重用半成品。

## 單次測試與核對

備份原始 `/boot/grub/grub.cfg`、`grubenv`、`/etc/default/grub` 和 `/etc/default/grub.d`，記錄原 Debian 選單 ID 與預設值。核對 GRUB 最後會載入 `/boot/grub/custom.cfg`，支援讀取及清除 `next_entry`。以下命令只適用於原本沒有 custom.cfg 的標準系統。重新登入後先從維護紀錄恢復各變數。以下每次在原 Debian 寫入前都重做這段核對。

```sh
set -eu
B=/boot/extreme-public
test -n "$DEBIAN_UUID"
for p in / /boot; do
    test "$(findmnt -nro TARGET,FSTYPE,UUID -T "$p")" = "/ ext4 $DEBIAN_UUID"
done
sudo grub-script-check /boot/grub/grub.cfg
sudo sh -ec 'cd /boot/extreme-public && sha256sum --strict -c SHA256SUMS'
state=$(sudo grub-editenv /boot/grub/grubenv list)
printf '%s\n' "$state"
test -z "$(printf '%s\n' "$state" | sed -n 's/^next_entry=//p')"
test "$(printf %s "$REV" | wc -c)" -eq 40
TRIAL=extreme-trial-$(printf %.12s "$REV")
DAILY=extreme-daily-$(printf %.12s "$REV")
sudo grep -F -- "--id '$TRIAL'" "$B/trial.cfg"
sudo grep -F -- "--id '$DAILY'" "$B/daily.cfg"
```

首次安排前只新增試開選單。記下原預設仍指向 Debian，查看實際內容後按 public 指南第 7 節安排 `grub-reboot "$TRIAL"`。需 sudo 且讀回 next_entry 正確才可手動重啟。無法證明單次機制可用時，保留原預設，由現場手選一次。

```sh
sudo test ! -e /boot/grub/custom.cfg
sudo install -m 644 "$B/trial.cfg" /boot/grub/custom.cfg
sudo grub-script-check /boot/grub/custom.cfg
sudo cmp "$B/trial.cfg" /boot/grub/custom.cfg
```

RAM 腳本在 Debian local-bottom 卸載原 ext4，再讓 udev 移入 /dev。腳本失敗停在現場救援，不自動重開。試開不自啟播放器。先重新透過 SSH 登入，核對有線網路、系統時間、核心、tmpfs 根、無 swap、無掛載原磁碟及無占用 PCM。若 `/sys/kernel/realtime` 不存在，才用 `uname -v` 確認 PREEMPT_RT。確定選到同批候選並已授權再啟動。

```sh
set -eu
test "$(findmnt -nro FSTYPE -M /)" = tmpfs
test "$(uname -r)" = 7.3.4-nuc-rt-cpucross
cat /proc/cmdline /proc/swaps
lsblk -o NAME,TYPE,FSTYPE,MOUNTPOINTS
timedatectl
sudo cat /etc/tidal-extreme/host.json
sudo systemctl start tidal-extreme.service
systemctl is-active tidal-extreme.service
test "$(sudo cat /run/nuc-ram-daily/confirmed)" = "$REV"
```

啟動前檢查實載模組 ID、簽章 taint、參數、拓撲、音訊核隔離、時鐘、私網、服務及 D90SE。僅嘗試寫入該 xHCI 的 MSI IRQ，要求 requested 和 effective affinity 都指向指定音訊核，不支援就停。播放器本身與儲存服務使用 work CPUs，啟動器以實際帳號檢查 writer 能改綁，依實際卡號選擇 PCM。`nohz_full` 是請求，開機核未必能使用。試播仍需核對實際 writer 與 IRQ。服務啟動後，核對本機閒置狀態、主程序核位、原生函式庫和儲存關窗才產生本次 confirmed，禁止手建。

照 public 指南第 7 節重做實載與短播檢查。保持音量和靜音不變，保留固定 100% 數位輸出告知和 10 秒倒數。登入、登出後若 `/status` 的 `account_sync` 仍為 `pending` 或 `failed`，先停下處理。成功時該欄位會消失，實際持久性仍須跨開機驗證。登入檔不會從其他主機匯入，不能把登入更新失敗視為已登出。此版不另存 RAM 內的播放佇列或一般設定，重新開機不自動播放。

停止時在播放器按停止，核對實際 PCM 已關閉，快取、登入同步和下載結束，再停服務。用維護紀錄中的實際母碟名稱設定 `DISK`。若仍掛載、在途不為零或有錯誤，就停下查明，勿強制卸載。

```sh
cat /proc/asound/D90SE/pcm0p/sub0/status
sudo systemctl stop tidal-extreme.service
sudo findmnt -rn -o SOURCE,TARGET
cat "/sys/class/block/$DISK/inflight"
```

正常重開返回原 Debian，重做上方原磁碟核對，重新安排單次開機，完全關機後冷啟並驗證 SSH、登入登出、DAC、跨率、曲尾、停止及釋放。再次回到原 Debian。

## 核准日用與撤回

**只有完成兩輪驗收並另獲同意時**，才從原 Debian 重做上方原磁碟核對。以下適用標準 Debian 13 的 `/etc/default/grub.d/*.cfg`，要求既有 `custom.cfg` 逐位元等於本次試開選單、沒有同名預設設定。先確認 `DAILY` 與候選完全吻合。日用入口沿用相同驗證，差別是通過開機條件後自動啟動服務。保留原 Debian 救援選項。

```sh
set -eu
sudo cmp "$B/trial.cfg" /boot/grub/custom.cfg
sudo test ! -e /etc/default/grub.d/99-extreme-public.cfg
sudo install -m 644 "$B/daily.cfg" /boot/grub/custom.cfg
sudo grub-script-check /boot/grub/custom.cfg
printf 'GRUB_DEFAULT=%s\n' "$DAILY" | sudo tee /etc/default/grub.d/99-extreme-public.cfg
sudo update-grub
sudo grub-script-check /boot/grub/grub.cfg
sudo grep -E 'set default=|^menuentry|custom.cfg' /boot/grub/grub.cfg
sudo grub-editenv /boot/grub/grubenv list
```

核對新預設、唯一日用 ID、原 Debian、空白 next_entry 與可手選的救援項目。任何一項有疑慮先撤回。要取消未使用的單次選擇，只在 next_entry 等於本次 TRIAL 時執行 `sudo grub-editenv /boot/grub/grubenv unset next_entry`。失聯時現場選 Debian，必要時用安裝 USB 救援。

撤回日用時先在 RAM 端停播釋放，現場選回原 Debian 並重做原磁碟核對。以下只移走已確認屬於本次的兩個設定。若只試開，跳過預設檔的兩行並將 daily.cfg 改為 trial.cfg。先核對備份目的地為空。

```sh
set -eu
sudo cmp "$B/daily.cfg" /boot/grub/custom.cfg
sudo grep -Fx "GRUB_DEFAULT=$DAILY" /etc/default/grub.d/99-extreme-public.cfg
sudo mv -n /etc/default/grub.d/99-extreme-public.cfg "$B/withdrawn-default"
sudo mv -n /boot/grub/custom.cfg "$B/withdrawn-menu"
sudo update-grub
sudo grub-script-check /boot/grub/grub.cfg
sudo grep -E 'set default=|^menuentry' /boot/grub/grub.cfg
sudo grub-editenv /boot/grub/grubenv list
```

核對原預設、空白 next_entry，冷啟 Debian 成功後才逐項處理本次新增的 `/boot/extreme-public`、`/usr/lib/modules/7.3.4-nuc-rt-cpucross`、`/opt/tidal-extreme` 和 `/var/lib/extreme-host`。最後一處含私人資料，先依本人意願保全或清除。確認無程序及其他檔案使用新增帳號、群組，才以 `sudo userdel tidal-extreme` 移除本次帳號，核對同名群組。原套件變更按 public 指南第 8 節逐項試算。
