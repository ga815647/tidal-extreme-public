# Source Pages 與 xHCI 單槽傳輸

[專案首頁](../README.md) · [系統架構](ARCHITECTURE.md) · [硬體條件](../INSTALL.zh-TW.md#先確認手邊的設備) · [核心與模組重建](../REBUILD.md#l3-module-sources)

本文限定 Beta 1 的 L3 路徑、`7.3.4-nuc-rt-cpucross` 與通過 `hs_profile` 的 USB High Speed 裝置。整首 PCM 在起播前備妥。控制器每個端點最多有一筆在途傳輸，OUT 每筆一包，IN 每筆接收 4 B 顯式速率回授。

[完整資料流圖](images/l3-path.svg)中的藍色虛線代表控制與完成事件，綠色實線表示音訊資料，紫色點線表示回授。下文以雙聲道 FLAC 為例。

## 從封存到綁定

| 邊界 | 來源與條件 |
| --- | --- |
| 解碼 | [`stereo_s32le`](../src_rust/native_flac_worker/main.rs) 將 16 或 24 位元的有效樣本左移至 32 位元容器高位。左右交錯，每幀 8 B。[`tidal_memory.py`](../src/tidal_memory.py) 核對長度後以 `F_ADD_SEALS` 禁止寫入、增長、截短 PCM `memfd` 或再加封印。 |
| ALSA | [`start_source_pages`](../src_rust/rust_audio_core/src/pcm_direct.rs) 以 `SOURCE_BIND` 傳入 fd、起始偏移與長度。`snd_pcm_forward(pcm, 1)` 只推進啟動條件，`snd_pcm_start` 之前沒有將樣本寫入 ALSA ring。 |
| DMA | [`nuc_dma_lab.c`](../drivers/l3/sound/usb/nuc_dma_lab.c) 固定已駐留的 folio，建立 scatter-gather 表，核對每窗 IOVA 連續性與各原始區段首尾的 IOMMU 位址轉譯，拒絕 SWIOTLB。 |
| L3 | [`hs_prepare_dma`、`hs_attach`](../drivers/l3/sound/usb/hs_alsa.h) 檢查映射的世代、範圍與引用計數，保留每窗的 DMA 基址。[`hs_linux_open`](../drivers/l3/drivers/usb/host/hs_hcd.h) 核對裝置、端點狀態、空佇列與遞增世代，取得控制器使用權。 |

## 映射窗與傳輸邊界

![152 KiB 的 PCM 範圍映射至三個視窗，起點為 0、48、96 KiB。斜線區為共用的 16 KiB，末窗長 56 KiB。](images/pcm-windows.svg)

設 `B` 為本次綁定的位元組數，`p = prefix` 為相對於綁定起點的連續完成長度。每個窗的 `base[i]` 獨立取得，跨窗無須假設 DMA 位址相鄰。依 [`hs_slot`](../drivers/l3/drivers/usb/host/hs_flow.h) 與 [`hs_publish`](../drivers/l3/drivers/usb/host/hs_hcd.h)，準備下一筆 OUT 時使用下式。

```text
W = HS_WINDOW = 65,536 B     S = HS_STEP = 49,152 B
count = 1 + ceil(max(B - W, 0) / S)
range[i] = [i*S, min(i*S + W, B))
i = min(floor(p / S), count - 1)       0 <= p < B
dma = base[i] + (p - i*S)
```

兩個完整窗重疊 **16 KiB**，兩份映射指向相同 PCM 頁，無須複製重疊資料。距步距邊界尚有 8 B 時，即使下一包長達 200 B，也能沿用同一窗。最後一窗可超過一個步距。圖例中 `p = 148 KiB`，整除得到 3，`hs_slot` 將索引限制在 2，因此偏移為 `148 − 96 = 52 KiB`。

**xHCI 的 64 KiB 邊界**作用於 DMA 位址。假設 `dma` 低 16 位為 `0xfff0`、本包 48 B，`hs_publish` 會排入 16 B 的 Isoch TRB、32 B 的 Normal TRB，再附一個帶 IOC 的 Event Data TRB。三個 Transfer Request Block（TRB）組成一個 Transfer Descriptor（TD），仍只對應一個 USB 封包。

## 提交與回收

USB Audio 為 OUT、IN 各提交一個 USB Request Block（URB）。Linux 保留這兩個原始請求，各自描述首筆傳輸。穩態時 [xHCI 事件處理](../drivers/l3/drivers/usb/host/xhci-ring.c)呼叫 `hs_event`，將已匹配的 TD 移出佇列後，直接重用同一方向的 TD 結構。正常停止時原始 URB 各歸還一次，`actual_length` 無法表示累積的 PCM 進度。

```mermaid
sequenceDiagram
    participant A as USB Audio
    participant H as xhci-hcd
    participant X as xHCI
    participant D as DAC
    A->>H: OUT URB
    H->>H: hs_post(0) · hold first cycle
    A->>H: IN URB
    H->>H: hs_post(1) · hs_launch
    H->>X: Release IN then OUT, ring both doorbells
    loop While active, one event at a time
        alt OUT completion
            X->>D: One PCM packet
            X-->>H: OUT Event Data · tag, cc, n
            H->>H: Match identity, check cc and length
            H->>H: Advance prefix on valid OUT only
            opt More PCM and still active
                H->>X: Publish OUT using q and phase
            end
        else Independent IN completion
            D-->>X: 4 B rate feedback
            X-->>H: IN Event Data · tag, cc, n
            H->>H: Match, check success and n = 4
            H->>H: Validate Q16 before updating q
            opt Still active
                H->>X: Publish IN
            end
        end
    end
    Note over A,H: End of span, quiesce or fault stops refill
    loop Each terminal receipt
        H->>H: xhci_hs_give · set gave bit
        H-->>A: Return original URB via USB core
        A->>H: hs_linux_callback · set callback bit
    end
    alt hs_drained and release checks pass
        A->>H: hs_linux_detach
    else Cleanup cannot prove safe release
        A->>A: hs_hold retains mappings
    end
```

圖中 OUT、IN 分支表示在 `xhci->lock` 下逐筆處理的事件。裝置兩個端點可同時在途，完成順序無須交替。首次發布先等兩個 TD 都通過檢查，再依 IN、OUT 順序翻轉首個 TRB 的 cycle bit，最後依序寫入兩個 doorbell。後續 `HS_MORE` 僅補送剛完成的方向。

## 回授與相位

[`hs_length`、`hs_account`、`hs_receive_matched`](../drivers/l3/drivers/usb/host/hs_flow.h) 使用 Q16 定點數。`q` 是每個 High Speed 微幀的音訊幀數乘以 65,536，初值取 `(rate * 1024 + 62) / 125` 的整數商。OUT 與 IN 的 URB 間隔分別為 1 與 8 個微幀。

```text
frames = (phase + q) >> 16
n      = min(8 * frames, B - prefix)
phase  = (phase + q) & 0xffff         (OUT publication)
```

44.1 kHz 在 `phase = 0` 且 `q = 361267` 保持不變時，前四包依序為 5、6、5、6 幀，即 40、48、40、48 B。這是公式推算。IN 回授值必須落在 `nominal ± floor(nominal / 8)`，且不得超過 `25 << 16`。有效值只更新 `q`，保留相位餘數。OUT 不等候下一筆 IN。

## 完成位置與失敗條件

- **辨識傳輸**　`hs_event` 核對裝置、端點、ring、唯一 TD 及原始 URB。`hs_match` 檢查 `tag = (gen << 32) | issued`、待完成槽及另一槽的身分。兩個方向共用遞增的提交序號。無標籤的 ring 空通知只計數，不能推進位置。
- **提交與完成**　OUT 發布時增加 `submitted`。僅在持續運行、身分有效、完成碼 `cc = 1`、`n = len[0]` 且 `prefix + n = submitted` 時增加 `prefix`。短傳或長度不符會停止。無法對應的標籤令狀態成為 `unresolved`。
- **曲尾與暫停**　曲尾達 `prefix = B` 即停補。暫停以 `HS_QUIESCE` 停補，`hs_position` 只在無錯誤且 `hs_drained` 成立後才可將最後在途 OUT 計入位置。核心另核對提交工作已停止與計數相等才回報 `QUIESCED`。[Rust 狀態檢查](../src_rust/rust_audio_core/src/pcm_direct.rs)拒絕不確定、未對齊、倒退或越界的位置。
- **資源釋放**　[`snd_complete_urb`](../drivers/l3/sound/usb/endpoint.c) 在原始 URB 歸還時呼叫 `hs_linux_callback`。`hs_drained` 要求已停止、身分可判定、無 pending，且 `completed = gave = callbacks = opened`。這些欄位是位元遮罩。回呼記帳早於 USB core 釋放引用，`hs_sync` 因此另檢查 USB 使用計數與端點停止狀態。`hs_release` 核對映射引用、執行 `usb_kill_urb` 並解除綁定。無法證實安全回收時，`hs_hold` 保留相關物件至重開機。

`HS_TTL = 16 ms` 是核心用於檢查有效回授、OUT 進度及分階段停止的期限。這個值與單槽深度均無法推算端到端延遲。完成事件只支援主機側的傳輸記帳，DAC 緩衝水位、類比輸出時刻與音質仍需另行量測。
