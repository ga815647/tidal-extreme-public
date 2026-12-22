# 從乾淨 Debian 13 準備 Extreme 0.7.0-preview.2 public

**先確認手上的材料。** 四份 public 附件可驗包、解出播放器及驅動來源、準備相依套件與服務設定。完整試開另須同版的核心、受信任 L3 配對、RAM 根映像、主機服務及救援方案。這些項目沒有附在播放器內，請向主機整合者取得。缺件就停在對應步驟，保留可開機的 Debian。此流程尚未做實機驗收。

N4505、HS02、D90SE 是參考配置。CPU 型號不設白名單，依實機架構、核心能力、記憶體與[硬體路徑](../../../../docs/DAC-PREFLIGHT.md)判斷。每台都須符合相同的即時核心、受信任 L3 驅動配對、控制器、USB 埠及 DAC 條件。

本流程採用有線網路、Debian 13 amd64、GRUB、內部 eMMC 或 SATA／NVMe SSD 上的普通 ext4 根分割區，`/boot` 位於根分割區內。UEFI 可另掛 EFI 系統分割區。分離的 `/boot`、加密、RAID 或 LVM 可做唯讀盤點和驗包，另備適配方案才改機。已有整套 RAM 主機要暫時換播放器，走[同次開機切換](../../../../docs/INSTALL.md)。

若另有同版 `reference-host` 主機套件，請在開始前一併閱讀套件內 `packaging/extreme/reference-host/README.md`。套件需要原 Debian 的一般 sudo 帳號、已驗證可用的 `~/.ssh/authorized_keys`、原 GRUB、可用的系統校時、22 GiB 可用磁碟空間和足夠的 RAM。原始碼與核心材料在 public 四件之外。

## 1. 使用者先安裝 Debian

1. 從 Debian 官方 `www.debian.org/distrib/netinst` 取得 **Debian 13 amd64 netinst**。核對發行版與架構，依官方驗證說明核對簽章及 ISO 摘要。把映像寫入可清空的 USB 隨身碟，先核對容量和型號。netinst 用來將系統裝到內部 SSD 或 eMMC。從 Live USB 試用 Debian 並不會自動建立內部磁碟的救援系統或 Extreme RAM 根。
2. 備份目標碟，確認可還原，拔除無關儲存裝置。接妥有線網路、螢幕和鍵盤，從 USB 開機。**分割寫入前**交叉核對內部碟的型號、容量與現有分割區，無法識別就退出。不要按裝置順序猜測。只有確認可以整碟清空時才選使用整顆磁碟。按上述配置選 ext4 及 GRUB，別將 GRUB 裝到安裝 USB。
3. 建一般管理帳號，選 SSH server 與標準系統工具，略過桌面。可將 root 密碼留空，讓安裝程式授予第一位使用者 sudo。拔下 USB，驗證不用 USB 也能從 Debian 開機。保留 USB 的救援模式及現場開機選單。
4. 在本機執行下列命令。若缺 SSH 或 sudo，由現場管理員在 Debian 補裝 `openssh-server sudo`、啟用 `ssh.service` 並授予管理帳號 `sudo` 群組，重新登入再查。

```sh
ip -br -4 addr
systemctl is-active ssh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
sudo -v
sudo id -u
```

在同一可信區網從工作站以 `ssh 一般帳號@主機位址` 登入，透過現場指紋確認主機。由本人完成 SSH 金鑰與 sudo 驗證，最後一行應得到 `0`。交給 Codex 的資料只需連線別名、目標硬體與接線、允許的停機範圍、救援方式、附件位置與獨立取得的校驗資料。不要交付密碼、私鑰、TIDAL 登入碼、權杖或其他主機備份。不要把 SSH 或播放器轉送至公網。

## 2. Codex 從唯讀盤點開始

以下在目標 Debian 的一般帳號分段執行。每段核對結果才繼續，變更套件、開機與播放依授權處理。保留原始紀錄在本機。

```sh
cat /etc/os-release
dpkg --print-architecture
uname -r
lscpu
free -h
findmnt -no TARGET,SOURCE,FSTYPE,UUID,OPTIONS -T /
findmnt -no TARGET,SOURCE,FSTYPE,UUID -T /boot
lsblk -o NAME,TYPE,SIZE,MODEL,FSTYPE,MOUNTPOINTS
df -h / /boot
ip -br addr
ip route
timedatectl
systemctl is-active ssh
ss -ltn
command -v python3
sudo sh -c 'command -v grub-reboot && command -v grub-editenv'
sudo grub-editenv /boot/grub/grubenv list
sudo grep -E '^(menuentry|submenu)|next_entry|saved_entry' /boot/grub/grub.cfg
```

確認版本、amd64、系統根及 `/boot` 同屬已辨識的 內部磁碟分割區，記下兩者共用的原 Debian ext4 檔案系統 UUID，保存在重開機後仍可查閱的維護紀錄。確認具可用 Debian 項目、網路、DNS、時間、空間及救援途徑。8081 有其他服務、已有單次開機安排或有人使用時停止變更。不清楚 Secure Boot 或模組信任政策時先補查。缺 Python 時，可在確認維護範圍後以 `sudo apt-get update` 和 `sudo apt-get install python3` 補齊。

## 3. 先核對送驗附件，再解包

將同一批的四份檔案放在 `$HOME/public`，另從可信封裝紀錄取得整份 `SHA256SUMS` 的 64 碼 SHA-256、小寫完整 `source_revision` 和 `player_revision`。例如從工作站用 `scp -r public 一般帳號@主機位址:` 傳至尚無同名目錄的帳號家目錄。不能只拿同一份下載算出的摘要自證來源。

```sh
set -eu
P="$HOME/public"
B=extreme-0.7.0-preview.2-public
printf '可信 SHA256SUMS 摘要 > '
read -r PIN
test "${#PIN}" -eq 64
test "$(sha256sum "$P/SHA256SUMS" | cut -d' ' -f1)" = "$PIN"
(cd "$P" && sha256sum --strict -c SHA256SUMS)
D=$(mktemp -d "$HOME/extreme.XXXXXXXX")
tool=.agents/skills/tidal-extreme-tuning/scripts
tar -xOzf "$P/$B-source.tar.gz" "$B-source/$tool/debian13.py" > "$D/debian13.py"
python3 -IB "$D/debian13.py" "$P" --sha256 "$PIN"
```

僅使用同批來源包內的[準備程式](../scripts/debian13.py)。程式預設只讀，會核對 `0.7.0-preview.2`、public 版別、平台、內外清單、兩包內容、原生元件及播放器識別碼。人工再核對兩個完整 revision。`boot_ready=false` 表示尚無開機驗收。缺件、摘要或版本不符就停止。

以 `ip -br -4 addr` 確認此機固定或保留租約的私人 IPv4。未指定 `--listen` 時，候選服務只供本機。下列準備步驟會建立全新目錄，失敗時勿沿用半成品。各節沿用同一 shell 的變數。

```sh
printf '本機有線區網 IPv4 > '
read -r LAN
S="$D/stage"
python3 -IB "$D/debian13.py" "$P" --sha256 "$PIN" --prepare "$S" --listen "$LAN"
SRC="$S/source"
REV=$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["player_revision"])' "$P/RELEASE.json")
APP="$S/nuc-candidate-$(printf %.7s "$REV")"
test "$(cat "$APP/REVISION")" = "$REV"
(cd "$APP" && sha256sum --strict --quiet -c SHA256SUMS)
cd "$SRC"
sha256sum --strict --quiet -c SHA256SUMS
sh "$tool/linux-host-preflight.sh"
python3 -IB "$tool/dac-check.py"
```

按[主機條件](linux-host-tuning.md)核對實體 CPU、可用記憶體、PCI 控制器、USB 拓撲、埠、裝置、權限及 PCM 持有者。原 Debian 未載 L3 時不能取得試播結論。只有裝置識別吻合仍不足以啟用。

## 4. 準備 Debian 與 Python 相依套件

先檢查同版主機套件能否取得。若只有播放器，可在獨立的 Debian 13 amd64 建置環境驗證本節，讓目標機維持原狀。正式安裝要在**候選根映像的建置環境**重做，避免將測試帳號或家目錄帶進映像。相依項目見[系統清單](../../../../packaging/extreme/apt-packages.txt)及[Python 鎖檔](../../../../packaging/python-bundle-requirements.lock)。

```sh
cd "$SRC"
python3 -I -c 'import sys; sys.exit(sys.version_info[:2] != (3, 13))'
dpkg-query -W > "$D/packages.before"
sudo apt-get update
xargs -r -a packaging/extreme/apt-packages.txt sudo apt-get -s install binutils
```

確認來源可信，且沒有誤移除原核心、GRUB、SSH 或其他必要套件。逐項確認變更後再執行。`pip wheel` 會連線取得套件，`pyaes`、`ratelimit` 可能需從來源建置。離線時改用本機 Debian 套件庫，略過 `pip wheel`，將同平台已驗證的 wheel 放到 `$D/wheels`。找不到鎖定版本就停下，不自動放寬版本。

```sh
xargs -r -a packaging/extreme/apt-packages.txt sudo apt-get --no-remove install binutils
gst-inspect-1.0 faad
gst-inspect-1.0 qtdemux
python3 -I -m venv --system-site-packages "$D/venv"
PY="$D/venv/bin/python"
LOCK="$SRC/packaging/python-bundle-requirements.lock"
"$PY" -I -m pip --isolated wheel --no-deps --wheel-dir "$D/wheels" -r "$LOCK"
"$PY" -I -m pip --isolated install --no-index --find-links "$D/wheels" --only-binary=:all: --no-deps -r "$LOCK"
"$PY" -I -m pip check
"$PY" -IB - "$APP" <<'PY'
import ctypes, sys, gi, tidalapi
from pathlib import Path
gi.require_version("Gst", "1.0")
from gi.repository import Gst
Gst.init(None)
root = Path(sys.argv[1])
core = ctypes.CDLL(str(root / "src_rust/rust_audio_core/target/release/librust_audio_core.so"))
for symbol in (root / "PCM_ABI").read_text().split() + ["rac_session_new_interactive", "rac_transfer_fetch_progress"]:
    getattr(core, symbol)
PY
test -x "$APP/bin/srova-native-flac-worker"
```

鎖檔只固定版本。保留 wheel 的可信清單，在正式映像內的 `/opt/tidal-extreme/venv` 原地重建環境，使用相同鎖檔、`--system-site-packages` 及離線安裝命令重驗。不要搬移已建立的 venv 或改寫系統 Python。

## 5. 核心、L3 及主機服務

**必須另外取得本機適用的主機整合套件與可信清單。** Preview 2 的 Debian 安裝 tar 含參考機套件，請先依根目錄安裝指南驗包。任何缺項都不能靠調整識別碼、關掉驗簽或仿造服務回覆補足。

- **核心與配對模組。** 要有 `7.3.4-nuc-rt-cpucross` 的 amd64 即時核心、相符模組樹、開機驅動與受此核心信任的 `xhci-hcd.ko`、`snd-usb-audio.ko`。參考 image 和 headers 套件版號為 `7.3.4-1~bpo13+1+nuccpucross`，單裝兩包仍缺 L3。若另行建置，從 `$SRC` 依來源包 `REBUILD.md` 的 L3 段落，備妥同版核心建置樹、設定、產生的標頭、`Module.symvers`、完整 `vmlinux`、GCC 14 與 pahole。先建 xHCI，以四個匯出符號建 USB Audio。依[成品說明](../../../../RELEASE_PROVENANCE.md#核心與驅動)比對未簽章輸出，交由主機整合者完成簽署和信任驗證。
- **RAM 根與復原。** 需本機的 GRUB 獨立項目、搭配的 initramfs、可啟動 systemd 的 tmpfs 根、可還原的設定與資料儲存、SSH 和有線網路。主機套件必須以本機磁碟識別及記憶體預算建置，包含開機確認、失敗回退和移除清單。保留 Debian 的核心、模組、initramfs 與原預設。不可照搬其他主機的映像、機器識別、金鑰、帳號、開機參數或既有服務單元。
- **快取與帳號。** `ram.env` 須提供 `SROVA_RAM_DAILY_CACHE_SOCKET` 和 `SROVA_TIDAL_AUDIO_CACHE_DIR`。播放器初始化就需要[快取服務](../../../../src/tidal_cache_gate.py)分別接收 `open\n`、`close\n` 並在實際開窗和關窗完成後回 `OK\n`。須驗證非零額度、儲存設備、掛載及 I/O 收尾。核對 HOME、`SROVA_STATE_DIR` 與私人設定的可寫範圍。若要跨開機保留登入，按[登入程式](../../../../src/session_login.py)整合 `SROVA_ACCOUNT_SYNC_SOCKET` 的 `login\n`、`logout\n` 與 `ok\n` 回覆，另驗證登出不會還原舊憑證。
- **播放器。** 主機套件要先提供 `tidal-extreme.service`、`tidal-extreme` 系統帳號與群組、audio 權限、`/etc/tidal-extreme/ram.env`、服務順序及鎖頁限制。底層服務須在每次啟動前辨識唯一的 D90SE、接線與實際 PCM，核對該帳號 `~/.config/hiresti/audio_output.json` 的明確選擇，有歧義時拒絕啟動。勿預選卡號或沿用舊機資料。參考機的 4097 MiB 鎖頁限制等值見[安裝條件](../../../../docs/INSTALL.md#先確認主機)。`50-player.conf` 只補入已驗版本、worker 摘要和實際 [headless 入口](../../../../src/main_headless.py)，不會建立或啟用底層服務。核對環境檔沒有覆蓋這些值，停用探測模式，維持 Source Pages。
- **開機判讀。** 主機套件須符合[USB 狀態程式](../../../../src/services/usb_urb_settings.py)的單一 L3 試開識別、實載配對、D90SE、每筆一包、同時一筆、batch 0 與本次開機確認流程。檢查 `/run/nuc-ram-daily` 下的回退與確認狀態，勿手動建立 `confirmed`。

取得可信材料後，可在隔離建置環境查看核心包及未壓縮的已簽章模組。先把 `IMAGE_DEB`、`HEADERS_DEB`、`XHCI_KO`、`AUDIO_KO` 指向已驗證的實際檔案。

```sh
K=7.3.4-nuc-rt-cpucross
for deb in "$IMAGE_DEB" "$HEADERS_DEB"; do
    dpkg-deb -f "$deb" Package Version Architecture
done
for ko in "$XHCI_KO" "$AUDIO_KO"; do
    test "$(modinfo -F vermagic "$ko" | cut -d' ' -f1)" = "$K"
    test -n "$(modinfo -F signer "$ko")"
    modinfo -F sig_key "$ko"
    readelf -n "$ko"
done
```

對照[兩個 GNU Build ID](../../../../RELEASE_PROVENANCE.md#核心與驅動)，再由主機整合者確認核心 ABI、簽章有效及信任鏈。只讀得到 signer 並不足夠。勿對現行 Debian 核心熱換模組。

## 6. 組裝獨立候選映像

使用同版 `reference-host` 時，先在工作站以另備的簽章模組與核心、headers 及已驗 public 四件組成套件，交付套件目錄及獨立取得的整份 SHA256SUMS 摘要。工作站的 `build.py` 也能從已驗套件重建。確認兩邊 public 完全一致、指定的 `KIT` 是受保護的本機目錄、`KIT_PIN` 及 `WHEEL_PIN` 來自可信管道。依套件 README 建立與驗證 wheel 清單。安裝工具及系統相依項目後，在原 Debian 執行。

```sh
set -eu
H="$KIT/packaging/extreme/reference-host"
(cd "$KIT" && test "$(sha256sum SHA256SUMS | cut -d' ' -f1)" = "$KIT_PIN" && sha256sum --strict --quiet -c SHA256SUMS)
python3 -IB "$H/build.py" --verify "$KIT_PIN"
cmp "$P/SHA256SUMS" "$KIT/public/SHA256SUMS"
set -- --kit-pin "$KIT_PIN" --admin "$(id -un)" --listen "$LAN" --wheels "$D/wheels" --wheel-pin "$WHEEL_PIN"
sudo python3 -IB "$H/target.py" "$@"
```

預設音訊 CPU0、工作 CPU1。四個獨立實體核心例可在 `"$@"` 後另加 `--audio-cpu 2 --work-cpus 0-1,3`，盤點與準備兩次須一致。會核對在線、允許清單、SMT、原磁碟及 USB 裝置。任何不符停在盤點。核對完整結果及授權範圍，確認可復原再用相同參數加上 `--prepare`。

```sh
sudo python3 -IB "$H/target.py" "$@" --prepare
sudo sh -ec 'cd /boot/extreme-public && sha256sum --strict -c SHA256SUMS'
sudo cat /boot/extreme-public/trial.cfg
```

這條流程直接使用套件內經核驗的 public、目標機的 venv、主機服務及啟動器。第 3 節的 `50-player.conf` 僅供其他整合者參考，勿重複匯入。工具不會選擇開機項目。請按套件 README 在原 Debian 裝入試開選單，保留 GRUB 預設。不得在乾淨系統執行舊安裝器或 `switch-app.py`。未取得同版套件、目標不支援或無法驗證實際開機產物時，保留原系統。

## 7. 單次試開、驗收及冷開機

1. 在 Debian 確認備份與現場救援可用，沒有其他控制者或未完成寫入。先記下原 Debian 的完整選單 ID 為 `DEBIAN_ID`，按同版主機套件的安裝說明加入獨立項目。逐項核對原核心、initramfs、GRUB 設定、救援入口與**預設仍是 Debian**。確認 GRUB 選單可手動操作，環境區塊可用，產生的設定支援讀取及清除 `next_entry`。依產出的唯一選單 ID 設定 `TRIAL`，不要猜選單序號。

```sh
sudo grub-script-check /boot/grub/grub.cfg
sudo grep -E '^(menuentry|submenu)|next_entry|saved_entry' /boot/grub/grub.cfg
sudo grub-editenv /boot/grub/grubenv list
```

2. 沒有既有的 `next_entry` 且具備可驗證的單次機制才安排。單次選擇只改下次啟動，當機時仍需現場復原。確認 `next_entry` 等於指定 ID，原預設未改，再由獲准的操作者執行 `sudo systemctl reboot`。無法確認就取消本輪單次選擇，改由現場在保留 Debian 預設的選單手選一次。

```sh
test -n "$TRIAL"
sudo grub-reboot "$TRIAL"
sudo grub-editenv /boot/grub/grubenv list
```

3. 重新登入，先查實載結果。使用 reference-host 時，先按套件 README 核對 RAM 根、原磁碟釋放、SSH 及時間，獲准後手動啟動試開服務。使用本次確認過的 `LAN`，在候選機另備同版已驗證的來源包，從其根目錄執行。失聯、版本不符、回退中或未確認都不能試播。另查本次開機記錄、模組信任及啟動錯誤。

```sh
set -eu
test "$(findmnt -no FSTYPE /)" = tmpfs
test "$(uname -r)" = 7.3.4-nuc-rt-cpucross
if test -e /sys/kernel/realtime; then
    test "$(cat /sys/kernel/realtime)" = 1
else
    uname -v | grep -w PREEMPT_RT
fi
systemctl is-active tidal-extreme.service
systemctl show tidal-extreme.service -p User -p WorkingDirectory -p LimitMEMLOCK -p MainPID
pid=$(systemctl show tidal-extreme.service -p MainPID --value)
test "$pid" -gt 1
sudo readlink -f "/proc/$pid/cwd"
sudo cat "/proc/$pid/cwd/REVISION"
sudo grep -F librust_audio_core.so "/proc/$pid/maps"
sudo grep 'locked memory' "/proc/$pid/limits"
ss -ltn
tool=.agents/skills/tidal-extreme-tuning/scripts
sh "$tool/linux-host-preflight.sh" "$pid"
python3 -IB "$tool/dac-check.py"
```

4. 核對只有一個播放器，實際目錄、完整 revision、原生元件、服務權限、額度、[實載模組與硬體路徑](../../../../docs/DAC-PREFLIGHT.md)及本機監聽均相符。在可信區網用 `http://<主機位址>:8081/` 登入。登入前 `409 login_required` 可預期。登入後核對 `/api/version`、`python3 -IB "$tool/host-settings.py" --host "$LAN"` 與 `/api/system/usb-urb`，確認 `l3_ready`、帳號和選定 DAC。
5. **獨占固定 100% 數位音量。** 保留硬體音量告知、10 秒倒數及確認流程，維持系統、DAC、前級、擴大機與喇叭的音量與靜音。依[短測與停止](dac-compatibility.md)驗實際格式、幀進度、出聲、暫停、跨率、曲尾、[佇列](../../../../docs/INSTALL.md#核對佇列)及停止釋放。開機就緒不能代替播放驗收。
6. 停播、確認 PCM 與儲存釋放，正常重開回原 Debian。完成下方磁碟核對，重做第 1、2 步的單次指定，這次用 `sudo systemctl poweroff` 完全關機。冷機啟動後重做第 3 至 5 步，另驗 SSH、登入與登出持久性、裝置重新枚舉及回退。
7. **冷機驗收後再次停播，確認 PCM 關閉、暫時掛載與在途 I/O 全數釋放，正常重開回原 Debian。** 在原 Debian 再做一次下方核對。禁止在 tmpfs 根的 RAM 系統中變更 GRUB 預設。

兩次回到 Debian 都要從第 2 節的維護紀錄填入 `DEBIAN_UUID`，禁止從當下掛載結果自行回填。確認 `/` 和 `/boot` 都位於原 ext4 根，`next_entry` 已清空，原 Debian 選單仍在。任何不符就停止。

```sh
set -eu
printf '原 Debian ext4 UUID > '
read -r DEBIAN_UUID
test -n "$DEBIAN_UUID"
for path in / /boot; do
    test "$(findmnt -nro TARGET,FSTYPE,UUID -T "$path")" = "/ ext4 $DEBIAN_UUID"
done
sudo grub-script-check /boot/grub/grub.cfg
sudo grep -E '^(menuentry|submenu)' /boot/grub/grub.cfg
state=$(sudo grub-editenv /boot/grub/grubenv list)
printf '%s\n' "$state"
test -z "$(printf '%s\n' "$state" | sed -n 's/^next_entry=//p')"
```

僅在第 7 步核對通過、全部驗收完成並經同意後，從原 Debian 再核對 `TRIAL` 確實指向同批已驗核心及映像。使用 reference-host 時，依套件 README 改為同版獨立 `DAILY` 選單與預設，檢查新設定與 `next_entry` 仍空白，保留原 Debian 救援選單。試開項目只供手動啟動服務，不應設為日用。

## 8. 取消、救援與移除

- **尚未開機。** 若 `next_entry` 仍是本輪值，用 `sudo grub-editenv /boot/grub/grubenv unset next_entry`，再 `list` 核對。只有驗包或準備目錄時，結束建置環境並核對 `$D` 的實際位置和內容後，僅移除本輪產物。
- **啟動失敗或失聯。** 不反覆遠端重啟。現場選原 Debian 核心。選單不可用時，以保留的安裝 USB 進 Rescue mode，依先前記錄識別原 ext4 根與 EFI 分割區，再進入已掛載的 Debian 救援 shell。保存故障紀錄，依備份恢復原 GRUB 檔案和 Debian 預設，勿初始化磁碟。
- **已啟動或升為日用。** 按[停止及回退](linux-host-tuning.md)保存新狀態，確認無在途 I/O 或掛載。用現場選單回原 Debian。若採 saved 模式，從原 Debian 用 `sudo grub-set-default "$DEBIAN_ID"` 恢復已記錄的原 ID。按套件移除清單先撤回候選選單與設定，保留原核心和資料。適用時執行 `sudo update-grub`、`sudo grub-script-check /boot/grub/grub.cfg` 並讀回選單、`grubenv`。確認可從原預設冷啟動、根是 ext4、SSH 正常且無候選播放器後，才移除未使用的候選映像、模組和服務檔。
- 依 `dpkg-query -W` 與安裝前清單核對差異，只對本輪新增且不再需要的套件逐項試算 `sudo apt-get -s remove 套件名`。保留共用相依項目、帳號資料與較新的操作，勿自動續播。記下每步的通過、失敗及未驗項目。
