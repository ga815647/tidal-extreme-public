import {mountAdvanced} from "./advanced.js?v=9";

const launcherUrl = "https://extreme-remote.ga815647.chatgpt.site";
const launcherOrigin = new URL(launcherUrl).origin;
const bootInfo = `
    <div class="ns-boot-info" aria-live="polite" hidden>
      <dl><div><dt>本次開機</dt><dd></dd></div></dl>
      <p></p>
    </div>`;
const bootModes = {
    l3_ready:["L3 已就緒","OUT 1 包 × 1 URB，IN 回授 1 個 URB。"],
    l3_confirming:["L3 確認中","正在確認開機狀態，稍後可重開設定查看。"],
    daily:["日用原版","本次開機使用原版 USB 驅動。"],
    daily_confirming:["日用確認中","正在確認原版驅動的開機狀態。"],
    rollback_pending:["待回退","主機已排定下次開機回退。"],
    rolling_back:["回退中","主機正在回退，待重新開機後再確認。"],
    unverified:["未驗證","無法確認本次開機的音訊模式。"]
};

// Only static markup enters this template. Service values are set with textContent.
const template = `
<div class="ns-dock">
  <button type="button" class="ns-device" aria-haspopup="dialog">
    <svg aria-hidden="true" viewBox="0 0 24 24"><rect x="2" y="5" width="20" height="14" rx="3"/>
      <path d="M6 12h3"/><circle cx="16" cy="12" r="3"/></svg><span></span>
    <small class="ns-boot" id="ns-boot" hidden></small>
  </button>
  <button type="button" class="ns-gear" aria-label="設定" aria-haspopup="dialog">
    <svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.5"/>
      <path d="M9.5 2h5l.7 2.7 2 1.2 2.7-.7 2.5 4.3-2 2v1l2 2-2.5 4.3-2.7-.7-2 1.2-.7 2.7h-5l-.7-2.7-2-1.2-2.7.7-2.5-4.3 2-2v-1l-2-2 2.5-4.3 2.7.7 2-1.2Z"/></svg>
    <span>設定</span>
  </button>
</div>
<dialog class="ns-dialog" aria-labelledby="ns-heading">
  <div class="ns-head"><h2 id="ns-heading"></h2>
    <button type="button" class="ns-close" aria-label="關閉" autofocus>×</button>
  </div>
  <section class="ns-settings">
    <h3>音訊輸出</h3>
    ${bootInfo}
    <button type="button" class="ns-row ns-path">訊號路徑與 URB<span></span></button>
    <h3>系統</h3>
    <button type="button" class="ns-row ns-storage-open">進階音訊儲存</button>
    <h3>外觀</h3>
    <label class="ns-row">背景跟隨封面色<input type="checkbox" role="switch" checked data-pref="coverColor"></label>
    <label class="ns-row">顯示音源規格<input type="checkbox" role="switch" checked data-pref="sourceQuality"></label>
    <p>外觀設定只適用於此分頁，重新整理後重設。</p>
    <h3>TIDAL</h3>
    <div class="ns-login ns-catalog" hidden></div>
    <div class="ns-library" hidden></div>
    <dl class="ns-legacy-warp" aria-live="polite" hidden>
      <div><dt>下載偏好</dt><dd class="ns-preference"></dd></div>
      <div><dt class="ns-warp-label">WARP 代理支援</dt><dd class="ns-warp"></dd></div>
      <div class="ns-legacy-warp"><dt>開啟時的請求策略</dt><dd class="ns-policy"></dd></div>
      <div class="ns-legacy-warp"><dt>本次實際路徑</dt><dd>未知</dd></div>
    </dl>
    <label class="ns-row ns-warp-row" hidden>WARP<span class="ns-route"></span><input type="checkbox" role="switch" aria-label="啟用 WARP" class="ns-toggle-warp" aria-describedby="ns-warp-note"></label>
    <p class="ns-warp-note" id="ns-warp-note" role="status"></p>
    <div class="ns-home">
      <h3>主畫面</h3>
      <a class="ns-row ns-install" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer" hidden>
        安裝 Extreme
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 18 18 6M7 6h11v11"/></svg>
      </a>
      <p>iPhone 請在 Safari 點「分享」，再選「加入主畫面」。<br>
        Android 請在 Chrome 選單選「加到主畫面」。使用區網 HTTP 網址時，可能只會建立捷徑。</p>
    </div>
    <div class="ns-connection" hidden>
      <h3>目前連線</h3>
      <div class="ns-row"><span></span><button type="button">更換播放器</button></div>
    </div>
  </section>
  <section class="ns-signal">
    <dl>
      <div><dt>來源</dt><dd class="ns-source"></dd></div>
      <div><dt>實得格式</dt><dd class="ns-quality"></dd></div>
      <div><dt>輸出格式</dt><dd class="ns-output"></dd></div>
      <div><dt>DAC</dt><dd class="ns-name"></dd></div>
      <div><dt>輸出狀態</dt><dd class="ns-status" role="status"></dd></div>
    </dl>
    <h3>USB 傳輸設定</h3>
    ${bootInfo}
    <div class="ns-geometry"></div>
    <dl aria-live="polite">
      <div><dt>USB 生效上限</dt><dd class="ns-active"></dd></div>
      <div><dt>待套用</dt><dd class="ns-pending"></dd></div>
      <div><dt>需重啟</dt><dd class="ns-restart"></dd></div>
    </dl>
    <div class="ns-urb-editor"></div>
    <button type="button" class="ns-row ns-back" aria-label="設定">設定</button>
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
            guide.textContent = "在 Safari 開啟此頁，點「分享」，再選「加入主畫面」。";
        } else if (location.protocol === "http:") {
            const install = find(".ns-install");
            install.href = installUrl();
            install.hidden = false;
            guide.textContent = "請用 Chrome 開啟安裝頁，依提示配對播放器。";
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
    if (!value) return "未知";
    return [value.codec, value.bitDepth && value.bitDepth + " bit",
        value.bitrateKbps && value.bitrateKbps + " kbps", value.rate && value.rate / 1000 + " kHz",
        value.channels && value.channels + " 聲道"].filter(Boolean).join(" · ") || "未知";
}

function limit(profile, cap) {
    if (!Number.isInteger(cap) || cap < 0 || cap > 6) return "未知";
    if (profile == null || profile === String(cap)) return cap ? cap + " URB" : "驅動預設";
    if (typeof profile !== "string") return "未知";
    const match = /^(?:std)?([1-9]|1\d|2[0-4])x([0-6])$/.exec(profile);
    if (!match || Number(match[2]) !== cap) return "未知";
    return match[1] + " 包 × " + (cap ? cap + " URB" : "自動深度") +
        (profile.startsWith("std") ? "" : "（平均回授）");
}

export function mountSettings(root, {playback, request, nucCatalog = false,host = () => ({}),library}) {
    root.innerHTML = template;
    const find = selector => root.querySelector(selector);
    const dialog = find("dialog");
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
        const status = dac?.selected === false ? "未選擇" : available === false ? "離線" :
            available === true ? "已選且可用" : "待確認";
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
        device.setAttribute("aria-label", "訊號路徑，" + label);
        find(".ns-path span").textContent = label;
        find(".ns-name").textContent = identityName || "未知";
        const state = find(".ns-status");
        if (state.textContent !== status) state.textContent = status;
        find(".ns-source").textContent = source === "tidal" ? "TIDAL" : source || "未知";
        find(".ns-quality").textContent = format(sourceQuality);
        find(".ns-output").textContent = format(phase === "playing" ? output : null);
    }

    function showUsb(data) {
        const supported = data?.supported === true;
        // The kernel can report a live cap even when edits are disabled.
        const cap = limit(data?.active_profile,data?.active_cap);
        find(".ns-active").textContent = data === null ? "讀取中…" : cap === "未知" ? "未回報" : cap;
        find(".ns-pending").parentElement.hidden = !supported;
        find(".ns-restart").parentElement.hidden = !supported || typeof data.restart_required !== "boolean";
        advanced.usb(data);
        const unchanged = supported && data.restart_required === false && Number.isInteger(data.active_cap) &&
            data.active_cap === data.pending_cap && data.active_profile === data.pending_profile;
        find(".ns-pending").textContent = supported ?
            (data.pending_cap === null || unchanged ? "無" : limit(data.pending_profile,data.pending_cap)) : "未知";
        find(".ns-restart").textContent = supported && typeof data.restart_required === "boolean" ?
            (data.restart_required ? "是" : "否") : "未知";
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
            find(".ns-route").textContent = data === null ? "待確認" : "不可用";
            warpButton.checked = false;
            return;
        }
        if (manual) {
            const disable = data.enabled || data.running;
            find(".ns-route").textContent = data.enabled ? (data.ready ? "已啟用" : "未就緒") : "直連";
            warpButton.checked = disable;
            if (!note && data.enabled && !data.ready) warpNote.textContent = "WARP 無法使用，請切回直連。";
            if (!note && data.running && !data.enabled) warpNote.textContent = "服務仍在執行，可關閉以釋放記憶體。";
            warpButton.onchange = () => {
                warpButton.checked = disable;
                toggleWarp(!disable);
            };
            return;
        }
        find(".ns-preference").textContent = typeof data?.enabled === "boolean" ?
            (data.enabled ? "優先使用 WARP" : "直連") : "未知";
        find(".ns-warp").textContent = typeof data?.available === "boolean" ?
            (data.available ? "可用" : "不可用") : "未知";
        find(".ns-policy").textContent = data?.route === "direct" ? "直連" :
            data?.route === "warp_preferred" ? "優先使用 WARP" :
            data?.route === "direct_fallback" ? "暫時改用直連" : "未知";
    }

    async function toggleWarp(enabled) {
        if (changing || warpButton.parentElement.hidden) return;
        const owner = epoch;
        changing = warpButton.disabled = true;
        warpNote.textContent = enabled ? "正在啟動 WARP…" : "正在關閉 WARP…";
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
            "下載或連線使用中，請稍後再試。" : "切換未確認，請確認服務狀態後再試。";
        await read("/api/settings/tidal-warp",data => showWarp(data,note));
    }

    function showBoot(data) {
        // A legacy server supplies no evidence of its boot mode. Never infer L3 from cap=1.
        if (data?.boot_audio == null && badge.hidden) return;
        let mode = data?.boot_audio;
        if (typeof mode !== "string" || !Object.hasOwn(bootModes,mode) ||
            (mode === "l3_ready" && (data.d90se_detected !== true || data.active_cap !== 1 ||
                data.supported !== false))) mode = "unverified";
        const [label,description] = bootModes[mode];
        const dac = data?.d90se_detected === true ? "已偵測到 D90SE。" :
            data?.d90se_detected === false ? "未偵測到 D90SE。" : "";
        badge.textContent = label;
        badge.dataset.mode = mode;
        badge.hidden = false;
        device.setAttribute("aria-describedby",badge.id);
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
        find("h2").textContent = storage ? "進階音訊儲存" : signal ? "訊號路徑" : "設定";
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
