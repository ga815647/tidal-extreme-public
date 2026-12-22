# 從 TIDAL 到 USB DAC

[English](ARCHITECTURE.en.md) · [繁體中文首頁](../README.zh-TW.md)

想先了解為什麼要等整首歌備妥，請讀[播放設計](PLAYBACK-DESIGN.md)。這裡按實際資料流列出來源包中的程式入口。

## 選曲與控制

手機開啟 [Next 遙控頁](../src/ui_web/next/index.html)。[目錄請求](../src/ui_web/next/catalog-nuc.js)交給 NUC，主機持有 TIDAL 工作階段。瀏覽專輯和搜尋只更新畫面。[佇列操作](../src/ui_web/next/queue.js)會區分選播、插播、追加和移動。同一首歌出現兩次是兩個位置。無法播放的項目也須保留原位置，才能正確對應歌單操作。

編輯前，主機核對帳號、播放工作階段、佇列版本及目前位置。整批插播或追加一次生效，[曲目資料](../src/session_queue.py)跟著曲序更新。隨機播放中插播或移動歌曲時，[播放核心](../src_rust/playback_session/src/queue.rs)會以畫面上調整後的順序作為新曲序，保留隨機開關。當首和單曲循環設定不變。若回覆無法確認，遙控器先回讀，避免重複加入。

[播放服務](../src/session_service.py)掌握目前的播放目標。手機透過[狀態事件](../src/ui_web/next/playback.js)接收變更，用本機時鐘推算畫面進度。重新連線、定位或接近曲尾時，以主機確認的狀態為準。關掉網頁不會停止主機播放。

## 整首準備

1. 主機核對選曲、帳號及可用音源，再查[記憶體與磁碟快取](../src/tidal_memory.py)。磁碟裡有同一錄音，還要核對播放資格、音質與檔案身分。選曲取消、帳號變更或檔案改動時，先前的判斷不能沿用。
2. 沒有可重用的 PCM 時，先收齊壓縮音訊，再解碼到 Linux 記憶體檔案 `memfd`。符合條件的雙聲道 FLAC 使用[原生解碼器](../src_rust/native_flac_worker/main.rs)。16 或 24 位元樣本放在 32 位元容器的高位，低位補零。左右聲道交錯，每幀 8 位元組，保留原取樣率和有效精度。
3. 整首 PCM 完成後封存。下一首符合預載條件時，當首播放和後續下載可以重疊。預載不能決定曲尾接哪首，最後依主機的有效佇列處理。

## Source Pages 直送

[Rust 輸出](../src_rust/rust_audio_core/src/pcm_direct.rs)經 ALSA 開啟和設定硬體端點。PCM 格式、聲道數和取樣率必須同時相符。例如只接受三位元組 `S24_3LE` 的端點不能直接使用已備妥的 `S32_LE` 樣本。這版只用 Source Pages，直送失敗會回報錯誤。

參考 L3 由 USB Audio 驅動和 xHCI 控制器驅動配合，讓控制器以 DMA 讀取原始樣本頁。預映射在開始送樣前建立對應關係。播放時一筆 OUT 請求含一包，同時最多一筆在途，另有獨立的 IN 回授。每包能裝多幀，實際幀數受取樣率與有效回授影響。對應的 77 份驅動來源在來源包的 `drivers/l3/`。

[輸出狀態](../src/session_audio.py)按世代核對。自然曲尾要等最後一幀完成。手動換歌會讓當首先停止。若實體裝置失聯、完成位置不明，就不能用手機畫面推算的進度當作已送達的幀數。

[成品與重建](../RELEASE_PROVENANCE.md) · [安裝與回退](INSTALL.md) · [DAC 預檢](DAC-PREFLIGHT.md)
