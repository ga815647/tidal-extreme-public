import {tr} from "./language.js?v=1";
import {createLyrics} from "./lyrics.js?v=4";

const paths = {
    queue:"M3 5h18M3 11h12M3 17h7M16 15l5 3-5 3z",
    shuffle:"M3 6h2c6 0 8 12 13 12h3m-3-3 3 3-3 3M3 18h2c2 0 3-1 5-4m4-5q2-3 4-3h3m-3-3 3 3-3 3",
    repeat:"M4 13V9q0-3 3-3h13l-3-3m3 3-3 3m3 2v4q0 3-3 3H4l3-3m-3 3 3 3",
    prev:"M4 4h3v16H4zM19 4 7 12l12 8z",
    next:"M20 4h-3v16h3zM5 4l12 8-12 8z",
    pause:"M5.5 4.5Q5.5 3 7 3h1.5Q10 3 10 4.5v15Q10 21 8.5 21H7q-1.5 0-1.5-1.5zm8.5 0Q14 3 15.5 3H17q1.5 0 1.5 1.5v15Q18.5 21 17 21h-1.5Q14 21 14 19.5Z",
    resume:"M6 4.9q0-2 1.8-1l11.6 7.05q1.7 1.05 0 2.1L7.8 20.1q-1.8 1-1.8-1z"
};
const labels = {queue:tr("接下來", "Up next"), shuffle:tr("隨機播放", "Shuffle"), repeat:tr("重複播放", "Repeat"), prev:tr("上一首", "Previous"),
    next:tr("下一首", "Next"), pause:tr("暫停", "Pause"), resume:tr("繼續播放", "Resume"), now:tr("回到現播", "Back to now playing")};
const phases = {playing:tr("現正播放", "Now playing"), paused:tr("已暫停", "Paused"), preparing:tr("正在準備", "Preparing"), idle:tr("尚未播放", "Idle"),
    error:tr("播放失敗", "Playback failed"), confirming:tr("等待確認播放狀態", "Checking playback status")};
const activities = {resolve:tr("取得音源中", "Fetching source"), download:tr("下載中", "Downloading"), downloading:tr("下載中", "Downloading"),
    read:tr("讀取中", "Reading"), decode:tr("解碼中", "Decoding"), decoding:tr("解碼中", "Decoding"), waiting_for_stop:tr("等待切換", "Waiting to switch"), loading:tr("載入中", "Loading")};

function pendingStatus(s) {
    const {title,trackId,activity,stage,percent} = s.pending;
    const key = activity || stage;
    let label = Object.hasOwn(activities,key) ? activities[key] : tr("準備中", "Preparing");
    if ((key === "download" || key === "downloading") && Number.isInteger(percent)) {
        label += " " + percent + "%";
    }
    // Older hosts can keep A audible while preparing B. Only then does
    // the status need a name to distinguish it from the title below.
    const other = s.trackId !== trackId && title && !/^#?\d+$/.test(title) ? title : "";
    return other ? label + " · " + other : label;
}

function control(action) {
    return `<button type="button" data-control="${action}" aria-label="${labels[action]}">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[action]}"/></svg></button>`;
}

const markup = `
<div class="np-ambient" aria-hidden="true"></div>
<section class="np-full" aria-label="${tr("現播", "Now playing")}">
    <div class="np-heading">
        <div class="np-status" role="status"></div>
        <button type="button" class="np-lyrics-toggle" aria-expanded="false" aria-controls="np-lyrics" hidden>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16M4 10h11M4 15h16M4 20h8"/></svg>
            <span>${tr("歌詞", "Lyrics")}</span>
        </button>
        <button type="button" class="np-expand" aria-label="${tr("放大歌詞", "Expand lyrics")}" aria-haspopup="dialog" hidden>
            <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 4h6v6m0-6-7 7M10 20H4v-6m0 6 7-7"/></svg>
        </button>
    </div>
    <button type="button" class="np-cover" aria-label="${tr("開啟專輯", "Open album")}"><span>${tr("無封面", "No artwork")}</span></button>
    <section id="np-lyrics" class="np-lyrics" aria-label="${tr("歌詞", "Lyrics")}" tabindex="0" hidden></section>
    <div class="np-line"><h1></h1>${control("queue")}</div>
    <div class="np-by"><button type="button" class="np-artist"></button>
        <button type="button" class="np-album"></button></div>
    <button type="button" class="np-format"><strong></strong><span></span></button>
    <div class="np-seek" role="slider" tabindex="0" aria-label="${tr("播放位置", "Playback position")}" aria-valuemin="0">
        <div class="np-track"></div>
    </div>
    <div class="np-times"><time></time><span class="np-message" role="status"></span><time></time></div>
    <div class="np-deck">${["shuffle","prev","resume","next","repeat"].map(control).join("")}</div>
</section>
<section class="np-mini" aria-label="${tr("小播放器", "Mini player")}">
    <button type="button" class="np-summary" data-control="now" aria-label="${labels.now}" aria-describedby="np-summary-text">
        <span class="np-thumb" aria-hidden="true">♪</span>
        <span id="np-summary-text"><b></b><small></small></span></button>
    ${control("queue")}${control("resume")}
</section>
<dialog class="np-lyrics-modal" aria-labelledby="np-lyrics-label">
    <div class="np-lyrics-head">
        <div><strong id="np-lyrics-label">${tr("歌詞", "Lyrics")}</strong><small></small></div>
        <button type="button" class="np-collapse" aria-label="${tr("縮小歌詞", "Collapse lyrics")}" autofocus>×</button>
    </div>
    <button type="button" class="np-follow" hidden>${tr("回到目前歌詞", "Jump to current line")}</button>
    <div class="np-timing" role="group" aria-label="${tr("歌詞時間", "Lyrics timing")}" hidden>
        <button type="button" class="np-later" aria-label="${tr("歌詞延後 0.1 秒", "Delay lyrics by 0.1 seconds")}">${tr("延後", "Later")}</button>
        <output aria-live="polite"></output>
        <button type="button" class="np-earlier" aria-label="${tr("歌詞提前 0.1 秒", "Advance lyrics by 0.1 seconds")}">${tr("提前", "Earlier")}</button>
    </div>
</dialog>
<div class="np-unsupported">${tr("部分播放操作暫不支援。", "Some playback controls are unavailable.")}</div>`;

function time(value) {
    return Number.isFinite(value) ? Math.floor(value / 60) + ":" +
        String(Math.floor(value % 60)).padStart(2, "0") : "—";
}

// Paint once from the already decoded cover. Cross-origin art can be drawn,
// but its pixels cannot be read back by the page.
function artwork(panel, url) {
    panel.querySelectorAll("img").forEach(img => img.remove());
    const ambient = panel.querySelector(".np-ambient");
    ambient.replaceChildren();
    if (!url || !/^(https?:\/\/|\/(?!\/))/i.test(url)) return;
    const img = new Image();
    img.referrerPolicy = "no-referrer";
    img.alt = "";
    img.hidden = true;
    img.onload = () => {
        if (!panel.contains(img)) return;
        img.hidden = false;
        panel.querySelector(".np-thumb").append(img.cloneNode());
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 8;
        const ctx = canvas.getContext("2d");
        if (!ctx) return;
        ctx.imageSmoothingQuality = "high";
        ctx.drawImage(img, 0, 0, 8, 8);
        ambient.append(canvas);
    };
    panel.querySelector(".np-cover").append(img);
    img.src = url;
}

function ready(s, action) {
    if (s.source !== "tidal" || s.live || !s.target || !s.version) return false;
    const active = s.phase === "playing" || s.phase === "paused";
    if (["pause","resume","prev","next"].includes(action) && s.pending) {
        if (!s.pendingTarget || s.pending.autoplay == null ||
            !["downloading","waiting_for_stop","decoding"].includes(s.pending.stage)) return false;
        if (s.phase === "preparing") return s.target === s.pendingTarget &&
            s.trackId === s.pending.trackId;
    }
    return active;
}

function canSeek(s) {
    return ready(s) && s.canSeek === true && s.duration > 0 && Number.isFinite(s.position);
}

export function mountPlayer(root, {playback, navigate, request, account, favorites}) {
    const panel = document.createElement("div");
    panel.className = "np";
    panel.innerHTML = markup;
    root.append(panel);
    const find = selector => panel.querySelector(selector);
    const slider = find(".np-seek");
    const heart = favorites && favorites.button("track",null,true);
    if (heart) find(".np-line [data-control=queue]").before(heart);
    const lyrics = createLyrics(panel,{request,account,playback,repaint:() => paint(playback.get())});
    const [elapsed, duration] = panel.querySelectorAll("time");
    const toggles = panel.querySelectorAll('[data-control="resume"]');
    const life = new AbortController();
    const on = (el, event, handler) => el.addEventListener(event, handler, {signal:life.signal});
    let cover, drag, timer, opener, rendered, pressed, keyboard, revision = 0;

    let noticeTimer, seeking, switching;
    function markSwitch(button) {
        switching?.removeAttribute("aria-busy");
        switching = button;
        switching?.setAttribute("aria-busy","true");
    }
    function message(text) {
        clearTimeout(noticeTimer);
        find(".np-message").textContent = text;
        if (text) noticeTimer = setTimeout(() => message(""), 3500);
    }

    async function send(s, action, position) {
        if (document.hidden || !ready(s, action)) return;
        const request = ++revision;
        // Feedback belongs to this gesture. Only a playback snapshot changes the lamp.
        markSwitch(action === "next" || action === "prev" ? find(`[data-control=${action}]`) : null);
        if (action === "seek") {
            seeking = {request,position,target:s.target,epoch:s.version.epoch};
            progress(s);
        }
        message("");
        try {
            if (action === "repeat" || action === "shuffle") {
                const result = await playback.toggleMode(action);
                if (!result || request !== revision || result[action] !== playback.get()[action]) return;
                if (action === "shuffle") message(result.shuffle ? tr("已開啟隨機播放", "Shuffle on") : tr("已關閉隨機播放", "Shuffle off"));
                else message({off:tr("已關閉重複播放", "Repeat off"), all:tr("全部重複", "Repeat all"), one:tr("單曲重複", "Repeat one")}[result.repeat]);
            } else if (action === "seek") await playback.send({action,target:s.target,position});
            else await playback.send({action,target:s.target});
        } catch (error) {
            if (request === revision) message(error?.code === "conflict" ?
                tr("播放已變更，請重新操作", "Playback changed. Try again.") : tr("尚未確認", "Could not confirm ") + (labels[action] || tr("跳轉", "Seek")) + tr("結果", "."));
        } finally {
            if (request === revision) markSwitch(null);
            if (seeking?.request === request) {
                seeking = null;
                if (!life.signal.aborted) paint(playback.get());
            }
        }
    }

    function progress(s) {
        const position = drag?.value ?? seeking?.position ?? s.position;
        const delay = lyrics.follow(position,!drag && !seeking && s.phase === "playing");
        const value = time(position);
        if (elapsed.textContent !== value) elapsed.textContent = value;
        if (duration.textContent !== time(s.duration)) duration.textContent = time(s.duration);
        slider.setAttribute("aria-valuetext", value);
        if (position == null) slider.removeAttribute("aria-valuenow");
        else slider.setAttribute("aria-valuenow", String(Math.floor(position)));
        if (s.duration == null) slider.removeAttribute("aria-valuemax");
        else slider.setAttribute("aria-valuemax", String(s.duration));
        slider.style.setProperty("--played", (s.duration ? Math.min(1, position / s.duration) * 100 : 0) + "%");
        return Math.min(delay ?? 250,250);
    }

    function validDrag(s) {
        return canSeek(s) && drag.target === s.target && drag.epoch === s.version.epoch;
    }

    function cancel() {
        const id = drag?.id;
        drag = null;
        if (id != null && slider.hasPointerCapture(id)) slider.releasePointerCapture(id);
    }

    function paint(s) {
        clearTimeout(timer);
        if (document.hidden || life.signal.aborted) return;
        if (drag && !validDrag(s)) cancel();
        if (s.phase !== rendered?.phase) return render(s);
        if (root.hidden) return;
        if (root.hasAttribute("data-mini")) {
            // No progress bar in compact mode. Recheck only at the projected tail.
            if (s.phase === "playing" && s.duration && Number.isFinite(s.position)) {
                const delay = Math.max(250, (s.duration - s.position) * 1000);
                timer = setTimeout(() => paint(playback.get()), Math.min(delay, 2147483647));
            }
            return;
        }
        const delay = progress(s);
        // T2 alone projects position. Stop scheduling at rest and at the tail.
        if (!drag && !seeking && s.phase === "playing" && Number.isFinite(s.position)) {
            timer = setTimeout(() => paint(playback.get()), delay);
        }
    }

    function render(s) {
        if (document.hidden || life.signal.aborted) return;
        if (rendered?.target !== s.target) message("");
        if (seeking && (seeking.epoch !== s.version?.epoch || seeking.target !== s.target)) seeking = null;
        rendered = s;
        const track = s.track || {};
        if (track.cover !== cover) {
            cover = track.cover;
            artwork(panel, cover);
        }
        lyrics.update(s);
        const details = [];
        if (!s.live && s.pending) details.push(pendingStatus(s));
        if (!s.live && (s.failedSelection || s.lastSkip)) {
            const notice = globalThis.tidalSelectionNotice(s.failedSelection,s.lastSkip);
            if (notice) details.push(notice.replace(/#\d+\s*/g,""));
        }
        const status = details.join(" · ") || (s.live ? tr("直播", "Live") : phases[s.phase]);
        const indicator = find(".np-status");
        indicator.dataset.playing = String(s.phase === "playing");
        if (indicator.textContent !== status) indicator.textContent = status;
        const title = track.title || (s.pending?.trackId === s.trackId && s.pending?.title);
        find("h1").textContent = find(".np-summary b").textContent = title || (s.pending ? "…" : tr("未提供曲名", "Track title unavailable"));
        const compactStatus = !s.live && (s.phase === "playing" || s.phase === "paused") ? "" : status;
        find(".np-summary small").textContent = details.length ? status : [track.artist, compactStatus].filter(Boolean).join(" · ");
        const tidal = s.source === "tidal" && !s.live;
        if (heart) favorites.bind(heart,tidal ? s.trackId : null);
        find(".np-cover").disabled = !tidal || !track.albumId;
        for (const key of ["artist","album"]) {
            const link = find(".np-" + key);
            link.textContent = track[key] || "—";
            link.setAttribute("aria-label", link.textContent);
            link.disabled = !tidal || !track[key + "Id"];
        }
        find(".np-format").disabled = !!s.live;
        const q = s.sourceQuality;
        find(".np-format strong").textContent = q?.codec || tr("音源規格未知", "Unknown source format");
        find(".np-format span").textContent = [q?.bitDepth && q.bitDepth + " bit",
            q?.bitrateKbps && q.bitrateKbps + " kbps",
            q?.rate && q.rate / 1000 + " kHz"].filter(Boolean).join(" · ");
        const toggle = s.phase === "playing" || s.pending?.autoplay ? "pause" : "resume";
        for (const button of toggles) {
            button.dataset.control = toggle;
            button.setAttribute("aria-label", labels[toggle]);
            button.querySelector("path").setAttribute("d", paths[toggle]);
        }
        for (const button of panel.querySelectorAll("[data-control]")) {
            const key = button.dataset.control;
            if (key === "now") continue;
            if (key === "queue") { button.disabled = !tidal; continue; }
            const mode = key === "repeat" || key === "shuffle";
            button.disabled = !ready(s, key) || (mode && (s[key] == null || !playback.toggleMode));
            if (mode) {
                button.setAttribute("aria-pressed", String(key === "shuffle" ? !!s.shuffle :
                    s.repeat === "one" || s.repeat === "all"));
                button.dataset.mode = s[key] ?? "";
                button.setAttribute("aria-label", key === "repeat" && s.repeat === "one" ?
                    tr("單曲重複", "Repeat one") : key === "repeat" && s.repeat === "all" ? tr("全部重複", "Repeat all") : labels[key]);
            }
        }
        const missingControl = !s.target || s.repeat == null || s.shuffle == null ||
            !playback.toggleMode || !canSeek(s);
        find(".np-unsupported").hidden = !s.live && (!!s.pending || !s.source || (tidal &&
            (!(s.phase === "playing" || s.phase === "paused") || !missingControl)));
        slider.setAttribute("aria-disabled", String(!canSeek(s)));
        paint(s);
    }

    function move(event) {
        if (event.pointerId !== drag?.id) return;
        const box = slider.getBoundingClientRect();
        const fraction = Math.max(0, Math.min(1, (event.clientX - box.left) / box.width));
        drag.value = fraction === 1 ? drag.duration : Math.min(drag.duration, Math.round(fraction * drag.duration));
        progress(rendered);
    }
    on(slider, "pointerdown", event => {
        const s = playback.get();
        if (drag || event.button !== 0 || !canSeek(s) || s.target !== rendered.target ||
            s.version.epoch !== rendered.version?.epoch) return;
        slider.setPointerCapture(event.pointerId);
        drag = {id:event.pointerId, target:s.target, epoch:s.version.epoch, duration:s.duration};
        clearTimeout(timer);
        move(event);
    });
    on(slider, "pointermove", move);
    on(slider, "pointerup", event => {
        if (event.pointerId !== drag?.id) return;
        const s = playback.get();
        move(event);
        const value = drag.value;
        const commit = validDrag(s) && slider.hasPointerCapture(event.pointerId);
        cancel();
        if (commit) send(s, "seek", value);
        paint(s);
    });
    for (const type of ["pointercancel","lostpointercapture"]) on(slider, type, event => {
        if (event.pointerId !== drag?.id) return;
        cancel();
        paint(playback.get());
    });
    on(slider, "keydown", event => {
        const s = playback.get();
        const at = seeking?.position ?? s.position;
        const keys = {Home:0, End:s.duration, ArrowLeft:at-5, ArrowDown:at-5,
            ArrowRight:at+5, ArrowUp:at+5};
        if (!Object.hasOwn(keys,event.key)) return;
        event.preventDefault();
        if (!drag && canSeek(s) && s.target === rendered.target && s.version.epoch === rendered.version?.epoch) {
            send(s, "seek", Math.max(0,Math.min(keys[event.key],s.duration)));
        }
    });

    function back() {
        navigate({kind:"now",id:null});
        (opener || find(".np-cover")).focus();
        opener = null;
    }
    on(panel, "pointerdown", event => {
        pressed = event.target.closest("[data-control]") ? rendered : null;
    });
    // Enter activates on keydown, Space on keyup. Both synthesize detail=0
    // clicks, just like direct assistive technology activation.
    on(panel, "keydown", event => {
        const button = event.target.closest("[data-control]");
        if (!button || ["now","queue"].includes(button.dataset.control) ||
            ![" ", "Enter"].includes(event.key)) return;
        if (event.repeat || keyboard) {
            event.preventDefault();
            return;
        }
        keyboard = {button, key:event.key, snapshot:rendered, action:button.dataset.control};
    });
    function cancelKey() {
        keyboard = null;
    }
    on(panel, "focusout", cancelKey);
    on(window, "blur", cancelKey);
    on(document, "keyup", event => {
        const press = keyboard;
        if (!press || press.key !== event.key) {
            // Blur may have discarded the original keydown. Never let an
            // orphaned Space release synthesize an unbound transport click.
            if (event.key === " " && panel.contains(event.target) &&
                event.target.closest?.("[data-control]:not([data-control=now],[data-control=queue])")) {
                event.preventDefault();
            }
            return;
        }
        if (event.target !== press.button) {
            event.preventDefault();
            keyboard = null;
            return;
        }
        // Keep the original target through the browser's default click.
        setTimeout(() => { if (keyboard === press) keyboard = null; }, 0);
    });
    on(panel, "click", event => {
        const button = event.target.closest("button");
        if (!button || button.disabled) return;
        const action = button.dataset.control;
        if (button.matches(".np-lyrics-toggle")) return lyrics.toggle();
        if (button.matches(".np-expand,.np-collapse,.np-follow") || button.closest(".np-timing")) return;
        if (button.closest(".np-lyrics")) return lyrics.retry();
        if (action === "now") return back();
        if (button.matches(".np-format")) {
            button.dispatchEvent(new CustomEvent("open-signal", {bubbles:true}));
            return;
        }
        if (!action || action === "queue") {
            const kind = action || (button.matches(".np-artist") ? "artist" : "album");
            opener = button.closest(".np-full") ? button : opener;
            navigate({kind,id:rendered.track?.[kind + "Id"] ?? null});
            return;
        }
        const s = playback.get();
        const key = !event.detail && keyboard;
        if (key && (key.button !== button || key.action !== action)) return;
        const start = key ? key.snapshot : (event.detail && pressed ? pressed : rendered);
        if (key) keyboard = null;
        pressed = null;
        if (s.target === start.target && s.version?.epoch === start.version?.epoch &&
            s.phase === start.phase && s.pendingTarget === start.pendingTarget &&
            s.pending?.autoplay === start.pending?.autoplay) send(s, action);
    });
    on(document, "keydown", event => {
        if (event.key !== "Escape" || event.defaultPrevented) return;
        if (keyboard) cancelKey();
        else if (drag) { cancel(); paint(playback.get()); }
        else if (!find(".np-lyrics").hidden && !document.querySelector("dialog[open]")) {
            lyrics.close();
            find(".np-lyrics-toggle").focus({preventScroll:true});
        }
        else if (opener && root.hasAttribute("data-mini") && !document.querySelector("dialog[open]")) back();
        else return;
        event.preventDefault();
    });
    on(document, "visibilitychange", () => {
        cancelKey();
        markSwitch(null);
        seeking = null;
        clearTimeout(timer);
        cancel();
        if (document.hidden) lyrics.suspend();
        else render(playback.get());
    });
    const visibility = new MutationObserver(() => {
        cancel();
        if (!document.hidden) render(playback.get());
    });
    visibility.observe(root, {attributes:true, attributeFilter:["hidden","data-mini"]});
    const unsubscribe = playback.subscribe(render);
    render(playback.get());
    return () => {
        life.abort();
        lyrics.close();
        visibility.disconnect();
        unsubscribe();
        clearTimeout(noticeTimer);
        clearTimeout(timer);
        cancel();
        panel.remove();
    };
}
