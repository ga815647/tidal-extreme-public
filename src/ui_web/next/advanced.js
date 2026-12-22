import {tr} from "./language.js?v=1";
// Settings reads are scoped to the open pane. No background polling except
// during an explicit TIDAL device link, and no replay of an uncertain save.
const GiB = 2 ** 30;
const pcmLimits = [1,2,3,4];
const gib = bytes => Number.isSafeInteger(bytes) && bytes >= 0 ?
    Number((bytes/GiB).toFixed(3))+" GiB" : tr("未知", "Unknown");
const storagePath="/api/settings/tidal-storage";
const linkPath="/api/settings/tidal-login/";
const usbPath="/api/system/usb-urb";

export function mountAdvanced({dialog,request,host,playback,show,limit,library,afterLogin}) {
    const get = css => dialog.querySelector(css);
    let life = new AbortController(), timer, attempt, saving=false, identity, requestedAccount;
    const live = token => !token.aborted && dialog.open;
    async function send(path,token,data) {
        const options = data ? {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(data)} :
            {method:"GET",cache:"no-store"};
        const response=await request(path,{...options,signal:token},24000);
        const body=await response.json();
        if (!response.ok || !body || body.ok===false || body.error) throw Error(body?.error || "unknown");
        return body;
    }
    function reset() {
        clearTimeout(timer);
        life.abort();
        life=new AbortController();
        saving=false;
        identity=undefined;
        requestedAccount=undefined;
        binding=undefined;
        retained.hidden=true;
        panel?.reset();
        get(".ns-auth").textContent="";
        get(".ns-auth").removeAttribute("title");
        signout.hidden=true;
        if(attempt) {
            const key=attempt;
            attempt=null;
            send(linkPath+"cancel",undefined,{attempt:key}).catch(()=>{});
        }
        get(".ns-challenge").hidden=true;
        get(".ns-code").textContent="";
        get(".ns-account-note").textContent="";
        get(".ns-signin").disabled=false;
    }

    get(".ns-login").innerHTML='<div class="ns-row"><span class="ns-auth"></span>'+
        `<button type="button" class="ns-signin" hidden>${tr("登入", "Sign in")}</button>`+
        `<button type="button" class="ns-signout" hidden>${tr("登出", "Sign out")}</button></div>`+
        `<div class="ns-retained" hidden><p>${tr("原綁定已保留。請用原帳號重新登入，或解除綁定後換帳。", "Your account is still linked. Sign back in with that account or unlink it to switch accounts.")}</p>`+
        `<button type="button" class="ns-release ns-action">${tr("解除原帳號綁定", "Unlink previous account")}</button></div>`+
        `<div class="ns-challenge" hidden><p>${tr("在 TIDAL 裝置連結頁輸入此代碼，完成後回到這裡。", "Enter this code on the TIDAL device page, then return here.")}</p>`+
        `<strong class="ns-code"></strong><a href="https://link.tidal.com/" target="_blank" rel="noopener noreferrer" referrerpolicy="no-referrer">${tr("開啟 TIDAL", "Open TIDAL")}</a>`+
        `<button type="button" class="ns-cancel-login">${tr("取消連結", "Cancel linking")}</button></div>`+
        '<p role="status" class="ns-account-note"></p>'+
        '<p role="status" class="ns-account-sync"></p>';
    const signin=get(".ns-signin"), info=get(".ns-account-note");
    const cleanupWarning=tr("主機未能清除上次的登入資料。按「登入」會先重試清除。", "The host could not clear the previous sign-in. Select Sign in to try clearing it again.");
    const linkError=error=>{
        info.textContent=({logout_failed:cleanupWarning,different_account:tr("請使用原來的 TIDAL 帳號和地區。", "Use the original TIDAL account and region."),link_pending:tr("已有連結進行中，請稍後再試。", "Linking is already in progress. Try again later."),
            link_expired:tr("裝置代碼已過期，請重新登入。", "Device code expired. Sign in again."),already_connected:tr("已連結，請重新整理確認。", "Linked. Refresh to confirm.")})[error.message] ||
            tr("未能確認登入，請稍後再試。", "Could not confirm sign-in. Try again later.");
        attempt=null;
        signin.disabled=release.disabled=false;
        get(".ns-challenge").hidden=true;
        get(".ns-code").textContent="";
    };
    function poll(token) {
        timer=setTimeout(async ()=>{
            if (!live(token) || !attempt) return;
            try {
                const data=await send(linkPath+"poll",token,{attempt});
                if(!live(token)) return;
                if(data.pending===true) return poll(token);
                if(data.logged_in!==true) throw Error();
                attempt=null;
                get(".ns-code").textContent="";
                get(".ns-challenge").hidden=true;
                info.textContent="";
                signin.disabled=false;
                await playback.refresh();
                // The status push may already have started the account read.
                // Keep the current pane and its single in-flight request.
                if(live(token)) afterLogin();
            } catch(e) { if(live(token)) linkError(e); }
        },3000);
    }
    signin.onclick=async ()=>{
        if(!host().enabled || host().logged || signin.disabled || signoutInFlight) return;
        const token=life.signal;
        signin.disabled=release.disabled=true;
        info.textContent=tr("正在取得裝置代碼…", "Getting device code…");
        try {
            const data=await send(linkPath+"start",token,{});
            if(!live(token)) return;
            if(!data.attempt || !/^[A-Za-z0-9-]{4,16}$/.test(data.code)) throw Error();
            attempt=data.attempt;
            get(".ns-code").textContent=data.code;
            get(".ns-challenge").hidden=false;
            info.textContent=tr("等候 TIDAL 確認…", "Waiting for TIDAL…");
            poll(token);
        } catch(e) { if(live(token)) linkError(e); }
    };
    get(".ns-cancel-login").onclick=()=>show(false);

    const signout=get(".ns-signout"), auth=get(".ns-auth");
    const retained=get(".ns-retained"), release=get(".ns-release");
    const panel=library?.mount({root:get(".ns-library"),host});
    let binding;
    function loadBinding() {
        // A revoked SDK user is absent from playback status. Read the pinned
        // handles once for this pane, sharing the request with its library view.
        const pending=binding={scope:library.scope(),read:library.inspect()};
        pending.read.then(state=>{
            if (binding!==pending || pending.scope.aborted || host().logged ||
                state.status!=="reauth_required" || ![state.account,state.owner].every(v=>/^[a-f0-9]{32}$/.test(v))) return;
            pending.identity=state;
            retained.hidden=false;
        },()=>{}); // Never offer release without a verified pair.
    }
    release.onclick=()=>{
        if (binding?.identity && !binding.scope.aborted && host().logged===false && !signin.disabled)
            logout(binding.identity);
    };
    get(".ns-geometry").innerHTML=`<dl><div><dt>${tr("播放模式", "Playback mode")}</dt><dd class="ns-mode"></dd></div></dl>`;
    function update() {
        const {enabled,logged,account,logoutFailed,accountSync}=host();
        const sync=get(".ns-account-sync");
        const note=accountSync==="failed" ? (logged ? tr("登入資料未能儲存，重開機後可能需要重新登入。", "Could not save sign-in. You may need to sign in again after rebooting.") :
            tr("無法確認主機已清除登入資料，重開機後可能恢復原帳號。", "Could not confirm sign-out on the host. The previous account may return after a reboot.")) :
            accountSync==="pending" ? tr("正在儲存帳號狀態…", "Saving account status…") : "";
        if(sync.textContent!==note) sync.textContent=note;
        if (!logged && logoutFailed && !signin.disabled && !attempt) info.textContent=cleanupWarning;
        else if ((logged || !logoutFailed) && info.textContent===cleanupWarning) info.textContent="";
        if (!logged || !enabled || identity?.account!==account || identity?.epoch!==host().epoch) {
            identity=undefined;
        }
        if (!logged || !enabled) requestedAccount=undefined;
        else if (dialog.open && !get(".ns-settings").hidden) loadAccount();
        if (binding && (binding.scope.aborted || logged!==false || !library.enabled())) {
            binding=undefined;
            retained.hidden=true;
        }
        if (dialog.open && !get(".ns-settings").hidden) {
            if (logged===false && library?.enabled() && !binding) loadBinding();
            panel?.update(identity,binding?.read);
        }
        release.disabled=signin.disabled || signoutInFlight || accountSync==="pending";
        const name=identity?.display || (logged===true ? tr("已登入", "Signed in") : logged===false ? tr("未登入", "Signed out") : tr("待確認", "Pending"));
        auth.textContent=name;
        auth.title=name;
        signin.hidden=!enabled || logged!==false;
        signout.hidden=!identity;
        if (identity) signout.disabled=signoutInFlight || accountSync==="pending";
        get(".ns-storage-open").disabled=logged===false;
        get(".ns-mode").textContent=playback.get().output?.actual==="source-pages" ? tr("Source Pages 直送", "Source Pages direct") : tr("待確認", "Pending");
    }
    async function loadAccount() {
        const token=life.signal, state=host();
        const key=state.account+"-"+state.epoch;
        if (!state.enabled || !state.logged || !state.account || requestedAccount===key) return;
        requestedAccount=key;
        try {
            const data=await send(linkPath+"account",token);
            if (!live(token) || !host().logged || data.account!==state.account || host().account!==state.account ||
                !/^[a-f0-9]{32}$/.test(data.owner)) return;
            if (state.epoch!==host().epoch) return;
            identity={account:data.account,owner:data.owner,epoch:state.epoch,display:typeof data.display==="string"?data.display:""};
            signout.disabled=false;
            update();
        } catch { /* Retain the last verified login state when account details are unavailable. */ }
    }
    let signoutInFlight=false;
    signout.onclick=async ()=>{
        if(!identity || signout.disabled || !host().logged || host().account!==identity.account) return;
        logout(identity);
    };
    async function logout({account,owner}) {
        if(signoutInFlight || !confirm(tr("要登出這台 NUC 的 TIDAL 嗎？播放會停止，當前曲列會關閉。", "Sign out of TIDAL on this NUC? Playback will stop and the current queue will close."))) return;
        const token=life.signal, signedOut=!host().logged, scope=library?.scope();
        let confirmed=false;
        signoutInFlight=true;
        signout.disabled=true;
        try {
            const result=await send(linkPath+"logout",token,{account,owner});
            if (result.logged_in!==false) throw Error();
            if (scope!==library?.scope() && host().logged) return;
            confirmed=true;
            if(library?.enabled()) library.released(scope);
            if(live(token)) identity=undefined;
        } catch (error) {
            if(live(token)) info.textContent=error.message==="disable_warp" ?
                tr("請先關閉 WARP，再登出。", "Turn off WARP before signing out.") : tr("無法確認登出結果，請重新開啟設定。", "Could not confirm sign-out. Reopen Settings.");
            if(error.message==="disable_warp" && live(token)) signout.disabled=false;
        } finally {
            signoutInFlight=false;
            if (dialog.open && (!live(token) || scope!==library?.scope())) update();
        }
        await playback.refresh().catch(()=>{});
        if (live(token) && host().logged===false) {
            if (confirmed && signedOut) return update();
            const warning=info.textContent;
            show(false);
            if (!confirmed && !host().logoutFailed) info.textContent=warning;
        }
    }

    const usbForm=get(".ns-urb-editor");
    function usb(data) {
        usbForm.replaceChildren();
        if(!data) return;
        const hint=document.createElement("p");
        hint.setAttribute("role","status");
        if(!(host().enabled && host().logged && data.supported===true && data.profile_version===2 &&
             !data.restart_pending && data.allowed_profiles?.includes(data.pending_profile))) {
            hint.textContent=data.restart_pending ? tr("主機正等候重啟。", "Reboot pending.") : tr("此主機暫時只能查看 URB 上限。", "This host only reports the URB limit.");
            usbForm.append(hint);
            return;
        }
        usbForm.innerHTML=`<label class="ns-field">${tr("每個 URB 的封包數", "Packets per URB")}<select class="ns-packets"></select></label>`+
            `<label class="ns-field">${tr("URB 深度", "URB depth")}<select class="ns-depth"></select></label>`+
            `<button type="button" class="ns-action">${tr("儲存下次開機設定", "Save for next boot")}</button>`;
        const packets=get(".ns-packets"), depth=get(".ns-depth"), save=usbForm.querySelector("button");
        const known=data.allowed_profiles.filter(p=>/^(0|[1-6]|std(?:[1-9]|1\d|2[0-4])x[1-6]|16x6|24x4)$/.test(p));
        function split(p) {
            if (p==="0") return ["default","0"];
            if (p.startsWith("std")) return p.split("x");
            return p.includes("x") ? [p,"0"] : ["auto",p];
        }
        const names=new Set(known.map(p=>split(p)[0]));
        for (const value of names) {
            const name=value==="default"?tr("驅動預設", "Driver defaults"):value==="auto"?tr("自動", "Automatic"):value.startsWith("std")?
                value.slice(3)+tr(" 包", " packets"):limit(value,Number(value.split("x")[1]));
            packets.add(new Option(name,value));
        }
        const [group]=split(data.pending_profile);
        packets.value=group;
        function redraw() {
            save.disabled=saving || !known.includes(depth.value) || depth.value===data.pending_profile;
        }
        function fill() {
            const previous=depth.value || data.pending_profile;
            depth.replaceChildren();
            for(const p of known.filter(p=>split(p)[0]===packets.value)) {
                const [,cap]=split(p);
                depth.add(new Option(cap==="0"?tr("預設", "Default"):cap+" URB",p,false,cap===split(previous)[1]));
            }
            depth.closest("label").hidden=depth.length<=1;
            redraw();
        }
        packets.onchange=fill;
        depth.onchange=redraw;
        fill();
        hint.textContent=tr("儲存後須重開 NUC 才生效。重開會退出本次 RAM Preview，回到磁碟版。", "Reboot the NUC to apply. This will exit RAM Preview and return to the disk version.");
        usbForm.append(hint);
        save.onclick=async ()=>{
            if(save.disabled || saving) return;
            const token=life.signal, profile=depth.value;
            saving=save.disabled=packets.disabled=depth.disabled=true;
            hint.textContent=tr("正在儲存…", "Saving…");
            try {
                const result=await send(usbPath,token,{profile,expected_pending_profile:data.pending_profile});
                if(!live(token)) return;
                if(result.pending_profile!==profile) throw Error();
                saving=false;
                show(true);
            } catch(e) {
                if(!live(token)) return;
                saving=false;
                hint.textContent=e.message==="conflict"?tr("其他裝置已變更設定，請重開此頁確認。", "Another device changed the settings. Reopen this page to check them."):tr("儲存未確認，請重開此頁檢查下次設定。", "Save unconfirmed. Reopen this page to check the next boot settings.");
            }
        };
    }

    async function storage() {
        const token=life.signal;
        const pane=get(".ns-storage");
        pane.innerHTML=`<form><label class="ns-field">${tr("音訊 RAM 上限（GiB）", "Audio RAM limit (GiB)")}<input name="ram" type="number" inputmode="decimal" min="0" step="any" required></label>`+
            `<label class="ns-field">${tr("磁碟快取上限（GiB）", "Disk cache limit (GiB)")}<input name="disk" type="number" inputmode="decimal" min="0" step="any" required></label>`+
            `<p class="ns-usage"></p><p>${tr("RAM 包含現播、上一首與預載。磁碟快取保留下載的原始壓縮音訊。", "RAM holds the current, previous and preloaded tracks. The disk cache stores the original compressed audio.")}</p>`+
            `<p class="ns-storage-note" role="status">${tr("正在讀取容量…", "Reading limits…")}</p>`+
            `<button class="ns-action" type="submit" disabled>${tr("預覽變更", "Preview changes")}</button>`+
            `<button type="button" class="ns-dismiss" hidden>${tr("取消變更", "Cancel changes")}</button></form>`+
            `<button type="button" class="ns-stop ns-row" hidden>${tr("停止播放以調整容量", "Stop playback to adjust limits")}</button>`+
            `<button type="button" class="ns-row ns-return">${tr("返回設定", "Back to Settings")}</button>`;
        get(".ns-return").onclick=()=>show(false);
        const form=pane.querySelector("form"), note=get(".ns-storage-note");
        const ram=form.elements.ram, disk=form.elements.disk, save=form.querySelector("[type=submit]");
        const cancel=get(".ns-dismiss"), stop=get(".ns-stop");
        let base, review, pcm, confirmed=false;
        const pcmBytes=()=>pcm && Number(pcm.value)*GiB;
        const updateUse=data=>{
            ram.value=data.ram_limit_bytes/GiB;
            disk.value=data.disk_limit_bytes/GiB;
            if(pcm) pcm.value=data.pcm_limit_bytes/GiB;
            get(".ns-usage").textContent=tr("磁碟快取已用 ", "Disk cache used · ")+gib(data.disk_used_bytes??data.remaining_bytes);
        };
        function controls(busy) {
            ram.disabled=disk.disabled=busy || !!review;
            if(pcm) pcm.disabled=ram.disabled;
            cancel.hidden=!review;
            cancel.disabled=busy;
            save.disabled=busy || !base || (ram.valueAsNumber*GiB===base.ram_limit_bytes &&
                disk.valueAsNumber*GiB===base.disk_limit_bytes && pcmBytes()===base.pcm_limit_bytes);
        }
        function edit() {
            review=null;
            confirmed=false;
            save.textContent=tr("預覽變更", "Preview changes");
            note.textContent="";
            controls(false);
        }
        ram.disabled=disk.disabled=true;
        try {
            const data=await send(storagePath,token);
            if(!live(token)) return;
            if(![data.ram_limit_bytes,data.disk_limit_bytes,data.disk_used_bytes].every(Number.isSafeInteger)) throw Error();
            if(Object.hasOwn(data,"pcm_limit_bytes")) {
                if(!pcmLimits.some(n=>n*GiB===data.pcm_limit_bytes)) throw Error();
                get(".ns-usage").insertAdjacentHTML("beforebegin",
                    `<label class="ns-field">${tr("單曲 PCM 上限（GiB）", "PCM limit per track (GiB)")}<select name="pcm" aria-describedby="ns-pcm-note" required disabled></select></label>`+
                    `<p id="ns-pcm-note">${tr("最高檔比 4 GiB 少一幀（S32 雙聲道為 8 位元組）。用量隨曲長變化，受總 RAM 和可用記憶體限制。", "The maximum is one frame below 4 GiB (8 bytes for stereo S32). Actual use depends on track length, the RAM limit and available memory.")}</p>`);
                pcm=form.elements.pcm;
                for(const n of pcmLimits) pcm.add(new Option(n,n,n===4));
            }
            base=data;
            updateUse(base);
        } catch {
            if(live(token)) note.textContent=tr("無法讀取容量，請稍後重試。", "Could not read limits. Try again later.");
            return;
        }
        if(!host().enabled || !host().logged) { note.textContent=tr("此主機僅提供檢視。", "Read-only on this host."); return; }
        edit();
        const s=playback.get();
        if(s.phase!=="idle") {
            note.textContent=tr("調整容量前請先停止播放。暫停仍會占用音訊記憶體。", "Stop playback first. Paused tracks still occupy audio memory.");
            stop.hidden=!s.target || !!s.pending || !["playing","paused"].includes(s.phase);
            stop.onclick=async ()=>{
                if(!confirm(tr("停止目前播放並釋放音訊，再調整儲存容量？", "Stop playback and release audio memory to adjust storage limits?"))) return;
                stop.disabled=true;
                try {
                    await send("/api/playback/transport",token,{action:"stop",expected_target:s.target,expected_pending_target:null});
                    await playback.refresh();
                    if(live(token) && playback.get().phase==="idle") return show("storage");
                } catch { /* An uncertain stop must not repeat. */ }
                if(live(token)) note.textContent=tr("尚未確認停播，請返回檢查播放器。", "Stop unconfirmed. Go back and check the player.");
            };
        }
        cancel.onclick=edit;
        form.oninput=edit;
        form.onsubmit=async event=>{
            event.preventDefault();
            if(save.disabled || saving) return;
            const values={ram_limit_bytes:Math.round(ram.valueAsNumber*GiB),disk_limit_bytes:Math.round(disk.valueAsNumber*GiB)};
            if(pcm) values.pcm_limit_bytes=pcmBytes();
            if(!Object.values(values).every(Number.isSafeInteger) || values.ram_limit_bytes<=0 || values.disk_limit_bytes<0) {
                note.textContent=tr("RAM 須大於零，磁碟容量不可小於零。", "RAM must be positive and disk capacity cannot be negative.");
                return;
            }
            if(review?.requires_confirmation && !confirmed) {
                confirmed=true;
                note.textContent=tr("將立即刪除約 ", "This will immediately delete about ")+gib(review.estimated_freed_bytes)+tr(" 的本機音訊快取，之後重聽需要重新下載。", " of cached audio. Those tracks will need to download again.");
                save.textContent=tr("確認儲存並清除快取", "Save and clear cache");
                return;
            }
            saving=true;
            controls(true);
            note.textContent=review?tr("正在儲存…", "Saving…"):tr("正在檢查容量…", "Checking limits…");
            try {
                if(!review) {
                    const result=await send(storagePath+"/preview",token,values);
                    if(!live(token)) return;
                    if(result.requested_ram_limit_bytes!==values.ram_limit_bytes || result.requested_disk_limit_bytes!==values.disk_limit_bytes ||
                       result.requested_pcm_limit_bytes!==values.pcm_limit_bytes ||
                       typeof result.requires_confirmation!=="boolean" || !/^[0-9a-f]{64}$/.test(result.preview_token)) throw Error();
                    review=result;
                    note.textContent=review.requires_confirmation?tr("預計釋放 ", "Estimated space freed · ")+gib(review.estimated_freed_bytes)+tr("，剩餘 ", ", remaining · ")+gib(review.estimated_remaining_bytes)+"。":tr("不需刪除現有快取。", "No cached audio needs to be removed.");
                    save.textContent=review.requires_confirmation?tr("繼續確認", "Continue"):tr("儲存設定", "Save settings");
                } else {
                    const result=await send(storagePath,token,{...values,preview_token:review.preview_token});
                    if(!live(token)) return;
                    if(result.ram_limit_bytes!==values.ram_limit_bytes || result.disk_limit_bytes!==values.disk_limit_bytes ||
                       result.pcm_limit_bytes!==values.pcm_limit_bytes) throw Error();
                    base=result;
                    updateUse(result);
                    edit();
                    note.textContent=result.failures?.length?tr("已儲存，部分快取未能清除。", "Saved. Some cached files could not be removed."):tr("已儲存容量設定。", "Storage limits saved.");
                }
            } catch(e) {
                if(!live(token)) return;
                edit();
                note.textContent=({stale_preview:tr("快取內容已變更，請重新預覽。", "The cache changed. Preview again."),playback_active:tr("請先停止播放並等候下載結束。", "Stop playback and wait for downloads to finish."),
                    invalid_limits:tr("主機無法套用此容量。", "The host cannot apply these limits.")})[e.message] || tr("未確認儲存結果，請重新開啟此頁檢查。", "Save unconfirmed. Reopen this page to check.");
            } finally {
                if(live(token)) { saving=false; controls(false); }
            }
        };
    }
    return {reset,update,account:loadAccount,usb,storage};
}
