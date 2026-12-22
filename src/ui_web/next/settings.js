import {tr, language, changeLanguage} from "./language.js?v=1";
import {mountAdvanced} from "./advanced.js?v=10";

const launcherUrl = "https://extreme-remote.ga815647.chatgpt.site";
const launcherOrigin = new URL(launcherUrl).origin;
const bootInfo = `
    <div class="ns-boot-info" aria-live="polite" hidden>
      <dl><div><dt>${tr("本次開機", "Current boot")}</dt><dd></dd></div></dl>
      <p></p>
    </div>`;
const bootModes = {
    l3_ready:[tr("L3 已就緒", "L3 ready"),tr("OUT 1 包 × 1 URB，IN 回授 1 個 URB。", "OUT · 1 packet per URB, 1 URB in flight. IN · 1 feedback URB.")],
    l3_confirming:[tr("L3 確認中", "Checking L3"),tr("正在確認開機狀態，稍後可重開設定查看。", "Checking boot status. Reopen Settings shortly.")],
    daily:[tr("日用原版", "Stock driver"),tr("本次開機使用原版 USB 驅動。", "Booted with the stock USB driver.")],
    daily_confirming:[tr("日用確認中", "Checking driver"),tr("正在確認原版驅動的開機狀態。", "Checking stock driver boot status.")],
    rollback_pending:[tr("待回退", "Rollback pending"),tr("主機已排定下次開機回退。", "Rollback scheduled for the next boot.")],
    rolling_back:[tr("回退中", "Rolling back"),tr("主機正在回退，待重新開機後再確認。", "Rollback in progress. Check again after rebooting.")],
    unverified:[tr("未驗證", "Unverified"),tr("無法確認本次開機的音訊模式。", "Could not confirm the audio mode for this boot.")]
};

// Only static markup enters this template. Service values are set with textContent.
const template = `
<div class="ns-dock">
  <button type="button" class="ns-device" aria-haspopup="dialog">
    <svg aria-hidden="true" viewBox="0 0 24 24"><rect x="2" y="5" width="20" height="14" rx="3"/>
      <path d="M6 12h3"/><circle cx="16" cy="12" r="3"/></svg><span></span>
    <small class="ns-boot" id="ns-boot" hidden></small>
  </button>
  <button type="button" class="ns-gear" aria-label="${tr("設定", "Settings")}" aria-haspopup="dialog">
    <svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.5"/>
      <path d="M9.5 2h5l.7 2.7 2 1.2 2.7-.7 2.5 4.3-2 2v1l2 2-2.5 4.3-2.7-.7-2 1.2-.7 2.7h-5l-.7-2.7-2-1.2-2.7.7-2.5-4.3 2-2v-1l-2-2 2.5-4.3 2.7.7 2-1.2Z"/></svg>
    <span>${tr("設定", "Settings")}</span>
  </button>
</div>
<dialog class="ns-dialog" aria-labelledby="ns-heading">
  <div class="ns-head"><h2 id="ns-heading"></h2>
    <button type="button" class="ns-close" aria-label="${tr("關閉", "Close")}" autofocus>×</button>
  </div>
  <section class="ns-settings">
    <label class="ns-row"><span>${tr("語言", "Language")}</span>
      <select class="ns-language">
        <option value="zh-Hant" lang="zh-Hant">繁體中文</option>
        <option value="en" lang="en">English</option>
      </select>
    </label>
    <h3>${tr("音訊輸出", "Audio output")}</h3>
    ${bootInfo}
    <button type="button" class="ns-row ns-path">${tr("訊號路徑與 URB", "Signal path & URBs")}<span></span></button>
    <h3>${tr("系統", "System")}</h3>
    <button type="button" class="ns-row ns-storage-open">${tr("進階音訊儲存", "Audio storage")}</button>
    <h3>${tr("外觀", "Appearance")}</h3>
    <label class="ns-row">${tr("背景跟隨封面色", "Match background to artwork")}<input type="checkbox" role="switch" checked data-pref="coverColor"></label>
    <label class="ns-row">${tr("顯示音源規格", "Show source format")}<input type="checkbox" role="switch" checked data-pref="sourceQuality"></label>
    <p>${tr("外觀設定只適用於此分頁，重新整理後重設。", "Appearance settings apply to this tab and reset on refresh.")}</p>
    <h3>TIDAL</h3>
    <div class="ns-login ns-catalog" hidden></div>
    <div class="ns-library" hidden></div>
    <dl class="ns-legacy-warp" aria-live="polite" hidden>
      <div><dt>${tr("下載偏好", "Download preference")}</dt><dd class="ns-preference"></dd></div>
      <div><dt class="ns-warp-label">${tr("WARP 代理支援", "WARP proxy support")}</dt><dd class="ns-warp"></dd></div>
      <div class="ns-legacy-warp"><dt>${tr("開啟時的請求策略", "Request policy when enabled")}</dt><dd class="ns-policy"></dd></div>
      <div class="ns-legacy-warp"><dt>${tr("本次實際路徑", "Current route")}</dt><dd>${tr("未知", "Unknown")}</dd></div>
    </dl>
    <label class="ns-row ns-warp-row" hidden>WARP<span class="ns-route"></span><input type="checkbox" role="switch" aria-label="${tr("啟用 WARP", "Enable WARP")}" class="ns-toggle-warp" aria-describedby="ns-warp-note"></label>
    <p class="ns-warp-note" id="ns-warp-note" role="status"></p>
    <div class="ns-home">
      <h3>${tr("主畫面", "Home screen")}</h3>
      <a class="ns-row ns-install" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer" hidden>
        ${tr("安裝 Extreme", "Install Extreme")}
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 18 18 6M7 6h11v11"/></svg>
      </a>
      <p>${tr("iPhone 請在 Safari 點「分享」，再選「加入主畫面」。", "On iPhone, tap Share in Safari, then Add to Home Screen.")}<br>
        ${tr("Android 請在 Chrome 選單選「加到主畫面」。使用區網 HTTP 網址時，可能只會建立捷徑。", "On Android, choose Add to Home screen in Chrome. A local HTTP address may only create a shortcut.")}</p>
    </div>
    <div class="ns-connection" hidden>
      <h3>${tr("目前連線", "Connected to")}</h3>
      <div class="ns-row"><span></span><button type="button">${tr("更換播放器", "Switch player")}</button></div>
    </div>
  </section>
  <section class="ns-signal">
    <dl>
      <div><dt>${tr("來源", "Source")}</dt><dd class="ns-source"></dd></div>
      <div><dt>${tr("實得格式", "Received format")}</dt><dd class="ns-quality"></dd></div>
      <div><dt>${tr("輸出格式", "Output format")}</dt><dd class="ns-output"></dd></div>
      <div><dt>DAC</dt><dd class="ns-name"></dd></div>
      <div><dt>${tr("輸出狀態", "Output status")}</dt><dd class="ns-status" role="status"></dd></div>
    </dl>
    <h3>${tr("USB 傳輸設定", "USB transfer settings")}</h3>
    ${bootInfo}
    <div class="ns-geometry"></div>
    <dl aria-live="polite">
      <div><dt>${tr("USB 生效上限", "Active USB limit")}</dt><dd class="ns-active"></dd></div>
      <div><dt>${tr("待套用", "Next boot")}</dt><dd class="ns-pending"></dd></div>
      <div><dt>${tr("需重啟", "Reboot required")}</dt><dd class="ns-restart"></dd></div>
    </dl>
    <div class="ns-urb-editor"></div>
    <button type="button" class="ns-row ns-back" aria-label="${tr("設定", "Settings")}">${tr("設定", "Settings")}</button>
  </section>
  <section class="ns-storage" hidden></section>
</dialog>`;

function installUrl() {
    // The browser has already parsed the IPv4 octets and port. Send only the LAN endpoint.
    const ip = /^(?:10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}$/;
    const local = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local$/;
    const url = new URL(launcherUrl);
    if ((ip.test(location.hostname) || local.test(location.hostname)) && location.port !== "0")
        url.hash = location.host + (location.port ? "" : ":80");
    return url.href;
}

function mountLauncher(find) {
    const home = find(".ns-home");
    if (window.parent === window) {
        const guide = home.querySelector("p");
        if (/iPhone|iPad|iPod/.test(navigator.userAgent) ||
            (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) {
            guide.textContent = tr("在 Safari 開啟此頁，點「分享」，再選「加入主畫面」。", "Open this page in Safari, tap Share, then Add to Home Screen.");
        } else if (location.protocol === "http:") {
            const install = find(".ns-install");
            install.href = installUrl();
            install.hidden = false;
            guide.textContent = tr("請用 Chrome 開啟安裝頁，依提示配對播放器。", "Open the install page in Chrome and follow the pairing instructions.");
        }
        return;
    }

    const connection = find(".ns-connection");
    const change = connection.querySelector("button");
    function onLauncher(event) {
        if (event.source !== window.parent || event.origin !== launcherOrigin ||
            event.data !== "extreme:launcher") return;
        window.removeEventListener("message",onLauncher);
        home.hidden = true;
        connection.querySelector("span").textContent = location.host;
        connection.hidden = false;
        change.onclick = () => window.parent.postMessage("extreme:change-player",launcherOrigin);
    }
    window.addEventListener("message",onLauncher);
    window.parent.postMessage("extreme:ready",launcherOrigin);
    return () => {
        window.removeEventListener("message",onLauncher);
        change.onclick = null;
    };
}

function format(value) {
    if (!value) return tr("未知", "Unknown");
    return [value.codec, value.bitDepth && value.bitDepth + " bit",
        value.bitrateKbps && value.bitrateKbps + " kbps", value.rate && value.rate / 1000 + " kHz",
        value.channels && value.channels + tr(" 聲道", " ch")].filter(Boolean).join(" · ") || tr("未知", "Unknown");
}

function limit(profile, cap) {
    if (!Number.isInteger(cap) || cap < 0 || cap > 6) return tr("未知", "Unknown");
    if (profile == null || profile === String(cap)) return cap ? cap + " URB" : tr("驅動預設", "Driver defaults");
    if (typeof profile !== "string") return tr("未知", "Unknown");
    const match = /^(?:std)?([1-9]|1\d|2[0-4])x([0-6])$/.exec(profile);
    if (!match || Number(match[2]) !== cap) return tr("未知", "Unknown");
    return match[1] + tr(" 包 × ", " packets × ") + (cap ? cap + " URB" : tr("自動深度", "Automatic depth")) +
        (profile.startsWith("std") ? "" : tr("（平均回授）", " (averaged feedback)"));
}

export function mountSettings(root, {playback, request, nucCatalog = false,host = () => ({}),library}) {
    root.innerHTML = template;
    const find = selector => root.querySelector(selector);
    const dialog = find("dialog");
    const languageSelect = find(".ns-language");
    languageSelect.value = language;
    languageSelect.onchange = () => changeLanguage(languageSelect.value);
    const stopLauncher = mountLauncher(find);
    if (nucCatalog) find(".ns-catalog").hidden = false;
    const device = find(".ns-device");
    const gear = find(".ns-gear");
    const close = find(".ns-close");
    const prefs = root.ownerDocument.documentElement.dataset;
    const advanced = mountAdvanced({dialog,request,host,playback,show,limit,library,
        afterLogin() {
            advanced.update();
            if (host().logged) read("/api/settings/tidal-warp",showWarp);
        }});
    let identity, confirmedName, opener, reading, epoch;
    const badge = find(".ns-boot");
    const delays = [2000,5000,12000,24000];
    let usbReading, bootTimer, retry = 0;

    function render({dac, phase, version, source, sourceQuality, output}) {
        advanced.update();
        // T2 can project "confirming" over its last valid snapshot at the tail or on resume.
        const current = version && phase === "playing" && output?.actual === "source-pages";
        const available = current && dac?.selected === true ? dac.available : null;
        const name = available === true ? dac.name : null;
        const status = dac?.selected === false ? tr("未選擇", "No device selected") : available === false ? tr("離線", "Offline") :
            available === true ? tr("已選且可用", "Selected and available") : tr("待確認", "Pending");
        if (epoch !== version?.epoch) {
            epoch = version?.epoch;
            if (dialog.open && !find(".ns-settings").hidden) {
                reading?.abort();
                showWarp(null);
            }
        }
        // /status may omit output_selected while availability proof is suspended.
        const key = JSON.stringify([version?.epoch, dac?.driver, dac?.device, dac?.selected === false]);
        // The selected device and the proof of live output are independent.
        if (key !== identity || (confirmedName && name && name !== confirmedName)) {
            identity = key;
            if (dialog.open && !find(".ns-signal").hidden && usbReading) readUsb();
            confirmedName = null;
        }
        if (available === false || dac?.selected === false) confirmedName = null;
        else if (name || dac?.configuredName) confirmedName = name || dac.configuredName;
        const identityName = name || (available !== false && (dac?.configuredName ||
            (phase !== "playing" && confirmedName)));
        const label = identityName || status;
        find(".ns-device span").textContent = label;
        device.setAttribute("aria-label", tr("訊號路徑，", "Signal path, ") + label);
        find(".ns-path span").textContent = label;
        find(".ns-name").textContent = identityName || tr("未知", "Unknown");
        const state = find(".ns-status");
        if (state.textContent !== status) state.textContent = status;
        find(".ns-source").textContent = source === "tidal" ? "TIDAL" : source || tr("未知", "Unknown");
        find(".ns-quality").textContent = format(sourceQuality);
        find(".ns-output").textContent = format(phase === "playing" ? output : null);
    }

    function showUsb(data) {
        const supported = data?.supported === true;
        // The kernel can report a live cap even when edits are disabled.
        const cap = limit(data?.active_profile,data?.active_cap);
        find(".ns-active").textContent = data === null ? tr("讀取中…", "Reading…") : cap === tr("未知", "Unknown") ? tr("未回報", "Not reported") : cap;
        find(".ns-pending").parentElement.hidden = !supported;
        find(".ns-restart").parentElement.hidden = !supported || typeof data.restart_required !== "boolean";
        advanced.usb(data);
        const unchanged = supported && data.restart_required === false && Number.isInteger(data.active_cap) &&
            data.active_cap === data.pending_cap && data.active_profile === data.pending_profile;
        find(".ns-pending").textContent = supported ?
            (data.pending_cap === null || unchanged ? tr("無", "None") : limit(data.pending_profile,data.pending_cap)) : tr("未知", "Unknown");
        find(".ns-restart").textContent = supported && typeof data.restart_required === "boolean" ?
            (data.restart_required ? tr("是", "Yes") : tr("否", "No")) : tr("未知", "Unknown");
    }

    const warpButton = find(".ns-toggle-warp");
    const warpNote = find(".ns-warp-note");
    let changing = false;
    function showWarp(data, note = "") {
        if (data?.ok !== true) data = null;
        const manual = data?.manual === true && typeof data.running === "boolean" &&
            typeof data.enabled === "boolean" && typeof data.ready === "boolean";
        const compact = manual || nucCatalog;
        for (const row of dialog.querySelectorAll(".ns-legacy-warp")) row.hidden = compact;
        warpButton.parentElement.hidden = !compact || host().logged === false;
        warpButton.disabled = changing || !manual;
        warpNote.hidden = false;
        warpNote.textContent = note;
        if (compact && !manual) {
            find(".ns-route").textContent = data === null ? tr("待確認", "Pending") : tr("不可用", "Unavailable");
            warpButton.checked = false;
            return;
        }
        if (manual) {
            const disable = data.enabled || data.running;
            find(".ns-route").textContent = data.enabled ? (data.ready ? tr("已啟用", "Enabled") : tr("未就緒", "Not ready")) : tr("直連", "Direct");
            warpButton.checked = disable;
            if (!note && data.enabled && !data.ready) warpNote.textContent = tr("WARP 無法使用，請切回直連。", "WARP unavailable. Switch back to direct.");
            if (!note && data.running && !data.enabled) warpNote.textContent = tr("服務仍在執行，可關閉以釋放記憶體。", "The service is still running. Turn it off to free memory.");
            warpButton.onchange = () => {
                warpButton.checked = disable;
                toggleWarp(!disable);
            };
            return;
        }
        find(".ns-preference").textContent = typeof data?.enabled === "boolean" ?
            (data.enabled ? tr("優先使用 WARP", "Prefer WARP") : tr("直連", "Direct")) : tr("未知", "Unknown");
        find(".ns-warp").textContent = typeof data?.available === "boolean" ?
            (data.available ? tr("可用", "Available") : tr("不可用", "Unavailable")) : tr("未知", "Unknown");
        find(".ns-policy").textContent = data?.route === "direct" ? tr("直連", "Direct") :
            data?.route === "warp_preferred" ? tr("優先使用 WARP", "Prefer WARP") :
            data?.route === "direct_fallback" ? tr("暫時改用直連", "Temporarily direct") : tr("未知", "Unknown");
    }

    async function toggleWarp(enabled) {
        if (changing || warpButton.parentElement.hidden) return;
        const owner = epoch;
        changing = warpButton.disabled = true;
        warpNote.textContent = enabled ? tr("正在啟動 WARP…", "Starting WARP…") : tr("正在關閉 WARP…", "Stopping WARP…");
        let result;
        try {
            const response = await request("/api/settings/tidal-warp",{
                method:"POST",headers:{"Content-Type":"application/json"},
                body:JSON.stringify({enabled})
            },36000);
            result = await response.json();
        } catch {
            // Re-read actual state. A lost response never causes a second write.
        } finally {
            changing = false;
        }
        if (!dialog.isConnected || !dialog.open || find(".ns-settings").hidden || owner !== epoch) return;
        reading?.abort();
        if (result?.ok === true && result.manual) return showWarp(result);
        const note = result?.error === "warp_busy" ?
            tr("下載或連線使用中，請稍後再試。", "Download or connection in use. Try again later.") : tr("切換未確認，請確認服務狀態後再試。", "Switch unconfirmed. Check service status and try again.");
        await read("/api/settings/tidal-warp",data => showWarp(data,note));
    }

    function showBoot(data) {
        // A legacy server supplies no evidence of its boot mode. Never infer L3 from cap=1.
        if (data?.boot_audio == null && !badge.dataset.mode) return;
        let mode = data?.boot_audio;
        if (typeof mode !== "string" || !Object.hasOwn(bootModes,mode) ||
            (mode === "l3_ready" && (data.d90se_detected !== true || data.active_cap !== 1 ||
                data.supported !== false))) mode = "unverified";
        const [label,description] = bootModes[mode];
        const dac = data?.d90se_detected === true ? tr("已偵測到 D90SE。", "D90SE detected.") :
            data?.d90se_detected === false ? tr("未偵測到 D90SE。", "D90SE not detected.") : "";
        badge.textContent = label;
        badge.dataset.mode = mode;
        badge.hidden = mode === "l3_ready";
        if (badge.hidden) device.removeAttribute("aria-describedby");
        else device.setAttribute("aria-describedby",badge.id);
        for (const block of dialog.querySelectorAll(".ns-boot-info")) {
            block.hidden = false;
            block.querySelector("dd").textContent = label;
            block.querySelector("p").textContent = [dac,description].filter(Boolean).join("\n");
        }
        if ((mode === "l3_confirming" || mode === "daily_confirming") && retry < delays.length)
            bootTimer = setTimeout(readUsb,delays[retry++]);
    }

    // Boot reads share one cancelable request across both panes, independent of WARP.
    async function readUsb() {
        clearTimeout(bootTimer);
        usbReading?.abort();
        const token = usbReading = new AbortController();
        const signalOpen = () => dialog.open && !find(".ns-signal").hidden;
        if (signalOpen()) showUsb(null);
        const data = await get("/api/system/usb-urb",token);
        if (token.signal.aborted) return;
        showBoot(data);
        if (signalOpen()) showUsb(data);
    }

    async function get(url,token) {
        try {
            const response = await request(url, {method:"GET",cache:"no-store",signal:token.signal});
            if (response.ok) return await response.json();
        } catch {
            // This optional host service may be unavailable.
        }
    }

    async function read(url,display) {
        const token = reading = new AbortController();
        display(null);
        const data = await get(url,token);
        if (!token.signal.aborted) display(data);
    }

    function show(signal, origin) {
        reading?.abort();
        const storage = signal === "storage";
        advanced.reset();
        find(".ns-settings").hidden = !!signal;
        find(".ns-signal").hidden = signal !== true;
        find(".ns-storage").hidden = !storage;
        find("h2").textContent = storage ? tr("進階音訊儲存", "Audio storage") : signal ? tr("訊號路徑", "Signal path") : tr("設定", "Settings");
        render(playback.get());
        if (!dialog.open) {
            opener = origin;
            dialog.showModal();
        }
        dialog.scrollTop = 0;
        close.focus({preventScroll:true});
        if (!signal && nucCatalog) readUsb();
        if (storage) advanced.storage();
        else if (signal) readUsb();
        else if (host().logged !== false) {
            advanced.account();
            read("/api/settings/tidal-warp",showWarp);
        }
        else { advanced.update(); showWarp(null); }
    }

    function fromPlayer(event) {
        show(true,event.target);
    }
    root.ownerDocument.addEventListener("open-signal",fromPlayer);
    gear.onclick = () => show(false,gear);
    device.onclick = () => show(true,device);
    find(".ns-path").onclick = () => show(true);
    find(".ns-storage-open").onclick = () => show("storage");
    find(".ns-back").onclick = () => show(false);
    close.onclick = () => dialog.close();
    dialog.onclose = () => {
        if (dialog.open) return;
        advanced.reset();
        reading?.abort();
        opener?.focus({preventScroll:true});
        // The appearance switch may have hidden the player button that opened this dialog.
        if (root.ownerDocument.activeElement !== opener) gear.focus({preventScroll:true});
    };
    const switches = dialog.querySelectorAll("[data-pref]");
    for (const input of switches) {
        input.onchange = () => {
            if (input.checked) delete prefs[input.dataset.pref];
            else prefs[input.dataset.pref] = "off";
        };
    }
    const unsubscribe = playback.subscribe(render);
    render(playback.get());
    if (nucCatalog) readUsb();
    return () => {
        unsubscribe();
        stopLauncher?.();
        clearTimeout(bootTimer);
        usbReading?.abort();
        advanced.reset();
        root.ownerDocument.removeEventListener("open-signal",fromPlayer);
        reading?.abort();
        dialog.onclose = null;
        dialog.close();
        for (const input of switches) delete prefs[input.dataset.pref];
        root.replaceChildren();
    };
}
