import {tr} from "./language.js?v=1";
// Only the visible Now Playing view reads lyrics. Project time from the same
// playback snapshot as the seek bar, without another clock or status poll.
export function createLyrics(panel, {request, account, playback, repaint}) {
    const button = panel.querySelector(".np-lyrics-toggle");
    const label = button.querySelector("span");
    const cover = panel.querySelector(".np-cover");
    const view = panel.querySelector(".np-lyrics");
    const modal = panel.querySelector(".np-lyrics-modal");
    const expand = panel.querySelector(".np-expand");
    const resume = panel.querySelector(".np-follow");
    const timing = panel.querySelector(".np-timing");
    const offset = timing.querySelector("output");
    const earlier = timing.querySelector(".np-earlier");
    const later = timing.querySelector(".np-later");
    const timingKey = "extreme.lyrics.advanceMs";
    let advance = 200;
    try {
        const saved = localStorage.getItem(timingKey);
        if (saved && Number.isInteger(+saved) && Math.abs(+saved)<=3000 && +saved%100===0) advance=+saved;
    } catch { /* Settings can still be adjusted when storage is disabled. */ }
    function showTiming() {
        offset.value = advance ? (advance > 0 ? tr("提前 ", "Earlier by ") : tr("延後 ", "Later by ")) +
            (Math.abs(advance)/1000).toFixed(1) + tr(" 秒", " s") : tr("原始時間", "Original timing");
        earlier.disabled = advance >= 3000;
        later.disabled = advance <= -3000;
    }
    function adjust(step) {
        advance = Math.max(-3000, Math.min(3000,advance+step));
        try { localStorage.setItem(timingKey,String(advance)); } catch { /* Use this tab. */ }
        showTiming();
        repaint();
    }
    earlier.onclick = () => adjust(100);
    later.onclick = () => adjust(-100);
    showTiming();
    let current, owner, job, stamps, active = -1;

    const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
    function center(smooth = false) {
        const line = view.children[active];
        if (!line) return;
        const top = line.offsetTop - (view.clientHeight - line.offsetHeight) / 2;
        view.scrollTo({top,behavior:smooth && !reduceMotion.matches ? "smooth" : "instant"});
    }
    function move(enlarge) {
        // Keep one lyric tree, one clock and the current reading position.
        const top = view.scrollTop / Math.max(1,view.scrollHeight-view.clientHeight);
        if (enlarge) {
            modal.insertBefore(view,resume);
            modal.showModal();
        } else {
            if (modal.open) modal.close();
            cover.after(view);
            resume.hidden = true;
        }
        if (stamps) center();
        else view.scrollTop = top * (view.scrollHeight-view.clientHeight);
    }
    expand.onclick = () => move(true);
    modal.querySelector(".np-collapse").onclick = () => move(false);
    modal.onclose = () => {
        if (!modal.open && modal.contains(view)) move(false);
    };
    function manual() {
        if (modal.open && stamps) resume.hidden = false;
    }
    view.addEventListener("wheel",manual,{passive:true});
    view.addEventListener("touchmove",manual,{passive:true});
    view.addEventListener("keydown",event => {
        if (["ArrowUp","ArrowDown","PageUp","PageDown","End","Home"].includes(event.key)) manual();
    });
    resume.onclick = () => {
        resume.hidden = true;
        view.focus({preventScroll:true});
        center();
    };

    function clear() {
        job?.abort();
        timing.hidden = true;
        resume.hidden = true;
        job = current = stamps = null;
        active = -1;
        view.replaceChildren();
        view.removeAttribute("aria-busy");
        view.scrollTop = 0;
    }
    function close() {
        if (view.hidden) return;
        if (modal.contains(view)) move(false);
        expand.hidden = true;
        modal.querySelector("small").textContent = "";
        clear();
        owner = null;
        view.hidden = true;
        cover.hidden = false;
        label.textContent = tr("歌詞", "Lyrics");
        button.setAttribute("aria-expanded","false");
    }
    function follow(position, playing) {
        if (!stamps || !Number.isFinite(position)) return;
        const at = position * 1000 + advance;
        let left = 0, right = stamps.length;
        while (left < right) {
            const mid = (left + right) >>> 1;
            if (stamps[mid] <= at) left = mid + 1;
            else right = mid;
        }
        const next = stamps[left] - at;
        // Share the seek bar timer but wake on the exact next lyric boundary.
        const delay = Number.isFinite(next) ? Math.max(1,Math.ceil(next)) : 250;
        if (left - 1 === active) return delay;
        const adjacent = playing && active >= 0 && left === active + 2 && at - stamps[left-1] < 300;
        view.children[active]?.removeAttribute("aria-current");
        active = left - 1;
        if (active < 0) { view.scrollTop = 0; return delay; }
        const line = view.children[active];
        line.setAttribute("aria-current","true");
        if (resume.hidden) center(adjacent);
        return delay;
    }
    function note(text, retry = false) {
        const message = document.createElement("p");
        message.setAttribute("role","status");
        message.textContent = text;
        view.replaceChildren(message);
        if (retry) {
            const again = document.createElement("button");
            again.type = "button";
            again.textContent = tr("重試", "Retry");
            view.append(again);
        }
    }
    async function load(id) {
        const controller = job = new AbortController();
        const {signal} = controller;
        view.setAttribute("aria-busy","true");
        note(tr("載入歌詞…", "Loading lyrics…"));
        try {
            const response = await request("/tidal/lyrics/" + id, {method:"GET",cache:"no-store",signal});
            if (signal.aborted || account() !== owner) return;
            if (!response.ok || response.headers.get("X-Tidal-Library-Account") !== owner)
                throw Error("Lyrics unavailable");
            const data = await response.json();
            if (signal.aborted || account() !== owner) return;
            if (data.error === "no_lyrics") return note(tr("此曲沒有歌詞", "No lyrics for this track"));
            if (data.synced === false && typeof data.text === "string" && data.text.trim()) {
                const plain = document.createElement("div");
                plain.textContent = data.text;
                view.replaceChildren(plain);
                return;
            }
            if (data.synced !== true || !Array.isArray(data.lines)) throw Error("Invalid lyrics");
            const lines = data.lines.filter(line => Number.isFinite(line?.ms) && line.ms >= 0 &&
                typeof line.text === "string" && line.text.trim()).sort((a,b) => a.ms - b.ms);
            if (!lines.length) return note(tr("此曲沒有歌詞", "No lyrics for this track"));
            const fragment = document.createDocumentFragment();
            for (const {text} of lines) {
                const el = document.createElement("div");
                el.textContent = text;
                fragment.append(el);
            }
            view.replaceChildren(fragment);
            stamps = lines.map(line => line.ms);
            timing.hidden = false;
            repaint();
        } catch {
            if (!signal.aborted && account() === owner) note(tr("歌詞暫時無法載入", "Lyrics temporarily unavailable"),true);
        } finally {
            if (job === controller) view.removeAttribute("aria-busy");
        }
    }
    function update(s) {
        const identity = account?.();
        const allowed = request && identity && s.source === "tidal" && !s.live &&
            !["idle","error"].includes(s.phase);
        // Pending selections never replace the lyrics of the audible track.
        const id = allowed && ["playing","paused"].includes(s.phase) &&
            /^[0-9]{1,20}$/.test(s.trackId) ? s.trackId : null;
        if (!allowed || identity !== owner || document.hidden || panel.parentElement?.matches("[hidden],[data-mini]"))
            close();
        button.hidden = !id && view.hidden;
        if (!view.hidden) modal.querySelector("small").textContent = s.track?.title || "";
        if (view.hidden || (id === current && view.childElementCount)) return;
        clear();
        current = id;
        if (id) load(id);
        else note(tr("等待播放…", "Waiting for playback…"));
    }
    function toggle() {
        if (!view.hidden) return close();
        owner = account?.();
        view.hidden = false;
        expand.hidden = false;
        cover.hidden = true;
        label.textContent = tr("封面", "Cover art");
        button.setAttribute("aria-expanded","true");
        update(playback.get());
    }
    function retry() {
        (modal.open ? view : button).focus({preventScroll:true});
        clear();
        update(playback.get());
    }
    // Retain only the open preference and account marker across screen lock.
    // A new accepted snapshot is required before fetching again.
    return {update,follow,toggle,close,retry,suspend:clear};
}
