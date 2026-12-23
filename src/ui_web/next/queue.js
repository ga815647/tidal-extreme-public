import {tr} from "./language.js?v=1";
import {IntentError} from "./contract.js?v=7";

const path = "/tidal/queue";
const text = value => typeof value === "string" ? value : "";
// Fold multiline radio credits, then omit only the display text rejected by
// session_queue._text. Python counts Unicode code points, even for astral names.
function display(value) {
    const line = text(value).replace(/[ \t]*[\u0000-\u001f\u007f]+[ \t]*/g," ").trim();
    if (/[\ud800-\udfff]|:\/\/|<[!/?a-zA-Z]/u.test(line)) return "";
    if (line.length > 2048 && [...line].length > 2048) return "";
    return line;
}
const validId = id => (typeof id === "string" || Number.isSafeInteger(id)) && /^[1-9]\d*$/.test(id);
const position = (index, length) => Number.isSafeInteger(index) && index >= 0 && index < length;
const native = item => validId(item?.id) && (!Object.hasOwn(item, "source") || item.source === "tidal");
const playable = item => native(item) &&
    item.playable !== false && item.available !== false && !item.unavailable;

// The host stores metadata by ID, so repeated occurrences must agree.
function checkAvailability(tracks) {
    const byId = new Map();
    for (const track of tracks) {
        if (!native(track)) continue;
        const id = String(track.id);
        const available = playable(track);
        if (byId.has(id) && byId.get(id) !== available) throw new IntentError("unconfirmed");
        byId.set(id, available);
    }
}

function artwork(item) {
    const url = text(item.cover) || text(item.image_url);
    return /^https:\/\/resources\.tidal\.com\/images\/[\w/-]+\.(?:png|jpe?g|webp)$/.test(url) ? url : "";
}

function trackRows(tracks, single) {
    // Keep unavailable entries in place so every later occurrence keeps its index.
    checkAvailability(tracks);
    return Array.from(tracks, (track, i) => {
        if (!native(track) || (!single && track.originalIndex !== undefined && track.originalIndex !== i))
            throw new IntentError("unconfirmed");
        const albumId = track.album_id ?? track.albumId;
        const artistId = track.artist_id ?? track.artistId;
        return {id:track.id, source:"tidal", title:display(track.title) || display(track.name),
            ...(validId(albumId) && String(albumId).length <= 19 ? {album_id:albumId} : {}),
            ...(/^[1-9]\d{0,18}$/.test(String(artistId)) && validId(artistId) ? {artist_id:artistId} : {}),
            artist:display(track.artist) || display(track.sub_title), cover:artwork(track),
            duration:Number.isFinite(track.duration) && track.duration > 0 ? track.duration : 0,
            quality:display(track.quality), ...(playable(track) ? {} : {playable:false})};
    });
}

function replacement({kind, tracks, index, context}, offline) {
    const single = kind === "single";
    const type = context?.type;
    if (!Array.isArray(tracks) || !position(index, tracks.length) || !playable(tracks[index]) ||
        (single ? tracks.length !== 1 || type !== "track" || String(tracks[0]?.id) !== context.id :
            kind !== "collection" || !["mix","trackRadio","artistRadio","artist","album","playlist","mysongs"].includes(type)) ||
        !/^[\w-]+$/.test(text(context.id)) || (offline && tracks.length !== 1)) {
        throw new IntentError("unconfirmed");
    }
    return {tracks:trackRows(tracks,single), start_index:index, context_id:context.id, context_title:display(context.title),
        context_type:type === "trackRadio" ? "tidal_radio_track" :
            type === "artistRadio" ? "tidal_radio_artist" : type,
        ...(offline ? {prepared_only:true} : {})};
}

function snapshot(body) {
    const {tracks, queue_index:cursor, queue_version:version, queue_length:length} = body;
    if (!Array.isArray(tracks) || (length !== undefined && length !== tracks.length) ||
        !position(cursor, tracks.length || 1) || !/^[!-~]+$/.test(text(version))) {
        throw new IntentError("unconfirmed");
    }
    checkAvailability(tracks);
    const committed = {tracks, cursor, version};
    if (body.pending_queue != null) {
        const {target, tracks:rows, queue_index:index, queue_length:size} = body.pending_queue;
        if (!/^[!-~]+$/.test(text(target)) || !Array.isArray(rows) || rows.length !== size ||
            !position(index,size) || !rows.every(native) || !playable(rows[index]))
            throw new IntentError("unconfirmed");
        checkAvailability(rows);
        committed.pending = {target, tracks:rows, cursor:index};
    }
    return committed;
}

// onChange refreshes playback after an acknowledgement. onQueueChange is
// driven by the shared feed (version for reorder/clear, absent for a new target).
export function createQueue({request = fetch, onChange = () => {}, online = () => true, foreground = () => null} = {}) {
    let current, reading, disposed = false, editing = false;
    const views = new Set();
    const visible = () => views.size && !globalThis.document?.hidden;
    function invalidate() {
        reading?.abort();
        reading = current = null;
    }

    async function fetchJSON(url, options, edit = false) {
        const response = await request(url, {cache:"no-store", redirect:"error", ...options});
        if (response.status === 409) throw new IntentError("conflict");
        if (response.status === 400) throw new IntentError("invalidQueue");
        const body = await response.json();
        if (body?.queue_changed) throw new IntentError("conflict");
        if (!response.ok || (edit && response.status !== 200) || !body || body.error || body.offline || body.ok === false)
            throw new IntentError("unconfirmed");
        return body;
    }

    function redisplay() {
        if (current) for (const render of views) render(current);
    }

    async function read() {
        if (disposed) return;
        invalidate();
        const controller = reading = new AbortController();
        const timer = setTimeout(() => controller.abort(), 7000);
        try {
            const data = snapshot(await fetchJSON(path, {method:"GET", signal:controller.signal}));
            if (controller !== reading) return;
            current = data;
            redisplay();
            return data;
        } catch {
            if (controller !== reading) return;
            for (const render of views) render(null);
            throw new IntentError("unconfirmed");
        } finally {
            clearTimeout(timer);
            if (controller === reading) reading = null;
        }
    }

    function onQueueChange(version) {
        if (disposed || (version && version === current?.version)) return;
        if (visible()) return read().catch(() => {});
        invalidate();
    }

    // An open menu belongs to the foreground selection at that time. A later
    // GET can confirm the same queue but must never authorize a different one.
    function checkEdit(intent, active) {
        const live = foreground();
        if (disposed || !active() || globalThis.document?.hidden) throw new IntentError("conflict");
        if (current?.pending) throw new IntentError("pendingQueue");
        if (live?.phase === "idle" && live.queueIndex === null) throw new IntentError("emptyQueue");
        if (live?.pending && (intent.kind === "insertNext" || intent.kind === "moveNext"))
            throw new IntentError("pendingQueue");
        if (live?.source !== "tidal" || live.live || !live.target || intent.target !== live.target ||
            !intent.version || intent.version !== live.queueVersion || intent.cursor !== live.queueIndex) {
            throw new IntentError("conflict");
        }
        return live;
    }

    async function edit(intent, active) {
        checkEdit(intent,active);
        const adding = intent.kind === "append" || intent.kind === "insertNext";
        let fields;
        if (adding) {
            const tracks = intent.tracks;
            if (!Array.isArray(tracks) || !tracks.some(playable)) throw new IntentError("invalidQueue");
            fields = {tracks:trackRows(tracks,tracks.length === 1)};
            if (!current) {
                const base = await read();
                if (!base || base !== current) throw new IntentError("conflict");
            }
        }
        const live = checkEdit(intent,active);
        if (current && !current.tracks.length) throw new IntentError("emptyQueue");
        if (!current || intent.version !== current.version || intent.cursor !== current.cursor) {
            await onChange();
            throw new IntentError("conflict");
        }
        const length = current.tracks.length;
        if (!adding) {
            const next = intent.kind === "moveNext";
            const destination = next ? current.cursor + 1 : length - 1;
            if (!position(intent.index,length) || intent.index <= protectedThrough(live) ||
                intent.index === destination || (next && !playable(current.tracks[intent.index])))
                throw new IntentError("conflict");
            fields = {from_index:intent.index,to_index:destination};
        }
        const action = !adding ? "reorder" : intent.kind === "insertNext" ? "insert_next" : "append";
        return send(action,{...fields,expected_queue_version:current.version},
            {target:live.target,length:length + (fields.tracks?.length || 0)});
    }

    async function queueAction(intent, active = () => true) {
        if (disposed) throw new IntentError("unconfirmed");
        if (["append","insertNext","moveEnd","moveNext"].includes(intent.kind)) {
            if (editing) throw new IntentError("conflict");
            editing = true;
            try { return await edit(intent,active); }
            finally { editing = false; }
        }
        const jump = intent.kind === "jump";
        const payload = jump ? null : replacement(intent, !online());
        if (jump) {
            if (current?.pending) throw new IntentError("pendingQueue");
            if (!current || intent.version !== current.version || intent.cursor !== current.cursor ||
                !position(intent.index, current.tracks.length) || !playable(current.tracks[intent.index])) {
                await read().catch(() => {});
                throw new IntentError("conflict");
            }
        } else if (!current) {
            const base = await read();
            if (!base || base !== current) throw new IntentError("conflict");
        }
        return send(jump ? "jump/" + intent.index : "replace",payload);
    }

    async function send(action, payload, edit) {
        const {cursor,version} = current;
        const headers = {"X-Srova-Next-Remote":"1", "X-Srova-Queue-Snapshot":cursor + ":" + version};
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 7000);
        let reply;
        // The feed can report this edit before its HTTP reply. A different
        // target, cursor or third version belongs to another operation.
        function matchesEdit() {
            const live = foreground();
            return live?.source === "tidal" && !live.live && live.target === edit.target &&
                live.queueIndex === cursor && (live.queueVersion === version || live.queueVersion === reply.queue_version);
        }
        try {
            reply = await fetchJSON(path + "/" + action, payload ? {method:"POST", signal:controller.signal,
                headers:{...headers, "Content-Type":"application/json"}, body:JSON.stringify(payload)} :
                {method:"GET", headers, signal:controller.signal},!!edit);
            if (edit) {
                if (reply.ok !== true || reply.queue_index !== cursor || reply.queue_length !== edit.length ||
                    !/^[!-~]+$/.test(text(reply.queue_version)) || reply.queue_version === version ||
                    (Object.hasOwn(reply,"playback_target") && reply.playback_target !== edit.target) ||
                    (!disposed && !matchesEdit()))
                    throw new IntentError("unconfirmed");
            } else if (reply.result !== "ok" && reply.ok !== true) throw new IntentError("unconfirmed");
        } catch (error) {
            // Even a timeout can mean the selection was accepted. Read back
            // without ever issuing a second write for this gesture.
            await read().catch(() => {});
            if (edit && !disposed) await onChange();
            throw error instanceof IntentError ? error : new IntentError("unconfirmed");
        } finally {
            clearTimeout(timer);
        }
        if (!disposed && edit) {
            // Publishing the new cursor can itself start the visible queue read.
            await onChange();
            if (!disposed && !matchesEdit()) {
                if (!reading) await read().catch(() => {});
                throw new IntentError("unconfirmed");
            }
            if (!reading) await onQueueChange(reply.queue_version);
        } else if (!disposed) await Promise.all([onQueueChange(),onChange()]);
        return reply;
    }

    return {read, queueAction, onQueueChange, redisplay,
        subscribe(render) { views.add(render); return () => views.delete(render); },
        dispose() { disposed = true; invalidate(); views.clear(); }};
}

function protectedThrough({queueIndex,pending}) {
    return pending ? Math.max(queueIndex,pending.index ?? Infinity) : queueIndex;
}

function node(tag, content = "") {
    const el = document.createElement(tag);
    el.textContent = content;
    return el;
}

export function mountQueue(root, {queue, navigate, playback}) {
    const page = node("section");
    page.className = "next-queue";
    const head = node("header"), back = node("button", "‹"), count = node("small");
    back.type = "button";
    back.setAttribute("aria-label", tr("返回", "Back"));
    back.addEventListener("click", () => navigate({kind:"back"}));
    head.append(back, node("h2", tr("接下來", "Up next")), count);
    const status = node("p", tr("正在讀取佇列…", "Loading queue…")), list = node("div");
    status.setAttribute("role", "status");
    page.append(head, status, list);
    root.replaceChildren(page);
    let first = true, closed = false, action = 0, closeMenu, receipt, pendingTarget;
    function clearReceipt() {
        receipt?.controls.remove();
        receipt = null;
    }
    function focusMore(index) {
        if (index != null) list.querySelector('[data-queue-more="'+index+'"]')?.focus({preventScroll:true});
    }
    function escape(event) {
        if (event.key === "Escape" && (closeMenu || receipt)) {
            event.stopPropagation();
            closeMenu?.();
            focusMore(receipt?.index);
            clearReceipt();
        }
    }
    root.addEventListener("keydown",escape);

    function upcoming(row, intent, moves) {
        const wrap = node("div"), more = node("button","⋯");
        wrap.className = "q-row";
        more.type = "button";
        more.dataset.queueMore = String(intent.index);
        more.setAttribute("aria-label",tr("更多，第 ", "More options for track ")+(intent.index+1)+tr(" 首", ""));
        more.setAttribute("aria-expanded","false");
        more.addEventListener("click", () => {
            const open = more.getAttribute("aria-expanded") === "true";
            closeMenu?.();
            clearReceipt();
            if (open) return;
            const controls = node("div");
            controls.className = "q-moves";
            async function choose(kind,event) {
                const move = event.currentTarget;
                if (closed || !move.isConnected || move.disabled) return;
                ++action;
                const pressed = receipt = {index:intent.index,controls,
                    x:event.clientX,y:event.clientY,at:performance.now()};
                for (const option of controls.children) option.disabled = true;
                more.focus({preventScroll:true});
                try {
                    await queue.queueAction({...intent,kind});
                    const result = kind === "moveNext" ? tr("已移到下一首", "Moved to play next") : tr("已移到佇列末尾", "Moved to end of queue");
                    const repeat = kind === "moveNext" && playback.get()?.repeat === "one";
                    move.textContent = result+"\n"+(repeat ? tr("單曲循環中", "Repeat one is on") : tr("（原第 ", "(previously track ")+(intent.index+1)+tr(" 首）", ")"));
                } catch (error) {
                    move.textContent = error.code === "pendingQueue" ? tr("換曲中，請稍後重新選擇。", "Switching tracks. Select again in a moment.") :
                        error.code === "conflict" ? tr("佇列已變更，請重新選擇。", "The queue changed. Select again.") :
                        tr("移動結果尚未確認，請重新核對佇列。", "Move unconfirmed. Check the queue again.");
                }
                pressed.at = performance.now();
            }
            for (const kind of moves) {
                const move = node("button",kind === "moveNext" ? tr("下一首播放", "Play next") : tr("移到佇列末尾", "Move to end of queue"));
                move.type = "button";
                move.setAttribute("aria-live","polite");
                move.addEventListener("click",event=>choose(kind,event));
                controls.append(move);
            }
            wrap.append(controls);
            more.setAttribute("aria-expanded","true");
            controls.firstElementChild.focus({preventScroll:true});
            controls.scrollIntoView({block:"nearest"});
            closeMenu = () => {
                controls.remove();
                more.setAttribute("aria-expanded","false");
                more.focus({preventScroll:true});
                closeMenu = null;
            };
        });
        wrap.append(row,more);
        return wrap;
    }

    function render(data) {
        closeMenu = null;
        const focused = document.activeElement?.dataset;
        if (!data) {
            count.textContent = "";
            status.textContent = tr("無法讀取佇列，請重新載入。", "Could not read queue. Reload to try again.");
            const retry = node("button", tr("重新載入", "Reload"));
            retry.type = "button";
            retry.addEventListener("click", refresh);
            list.replaceChildren(...(receipt ? [receipt.controls,retry] : [retry]));
            return;
        }
        const {pending,version} = data;
        const {tracks,cursor} = pending || data;
        if (pending?.target !== pendingTarget) {
            pendingTarget = pending?.target;
            first = true;
            ++action;
            clearReceipt();
        }
        const live = playback?.get();
        const after = !pending && live?.target && live.queueVersion === version && live.queueIndex === cursor ?
            protectedThrough(live) : Infinity;
        count.textContent = tracks.length + tr(" 首", tracks.length === 1 ? " track" : " tracks");
        const notices = [];
        if (pending) notices.push(tr("準備中，暫時無法變更佇列。", "Preparing. Queue changes are temporarily unavailable."));
        if (!tracks.length) notices.push(tr("佇列還沒有歌曲。", "Your queue is empty."));
        if (tracks.some(track => !playable(track)))
            notices.push(tr("部分歌曲無法在此播放。", "Some tracks cannot play here."));
        status.textContent = notices.join(" ");
        let restore;
        const rows = tracks.map((track, index) => {
            const row = node("button");
            row.type = "button";
            row.dataset.queueIndex = String(index);
            if (focused?.queueIndex === String(index)) restore = row;
            row.disabled = !!pending || !playable(track);
            if (index === cursor) row.setAttribute("aria-current", "true");
            const art = node("span", "♪");
            const url = track && artwork(track);
            if (url) {
                const img = node("img");
                img.alt = "";
                img.loading = "lazy";
                img.referrerPolicy = "no-referrer";
                img.addEventListener("error", () => { art.textContent = "♪"; });
                img.src = url;
                art.replaceChildren(img);
            }
            const copy = node("span");
            copy.append(node("strong", text(track?.title) || tr("無標題", "Untitled")), node("small", text(track?.artist)));
            row.append(node("small", String(index + 1)), art, copy);
            if (index === cursor) row.append(node("small", pending ? tr("準備中", "Preparing") : tr("目前", "Current")));
            if (pending) return row;
            row.addEventListener("click", async event => {
                if (closed || row.disabled) return;
                // A shorter queue can clamp scrollTop and expose a different
                // row under this touch. Ignore only a rapid repeat at that spot.
                if (receipt && event.detail && performance.now() - receipt.at < 400 &&
                    Math.hypot(event.clientX-receipt.x,event.clientY-receipt.y) < 16) return;
                const token = ++action;
                clearReceipt();
                status.textContent = "";
                try { await queue.queueAction({kind:"jump", index, cursor, version}); }
                catch (error) {
                    if (!closed && token === action) status.textContent = error.code === "conflict" ?
                        tr("佇列已變更，請重新選擇。", "The queue changed. Select again.") : tr("播放結果尚未確認，請查看現播。", "Check Now playing to confirm playback.");
                }
            });
            if (index <= after) return row;
            const moves = [];
            if (!live.pending && !row.disabled && index > cursor + 1) moves.push("moveNext");
            if (index < tracks.length - 1) moves.push("moveEnd");
            return moves.length ? upcoming(row,{index,cursor,version,target:live.target},moves) : row;
        });
        // Keep the pressed area in place across the commit. A fast second tap
        // must not land on the song that would otherwise slide underneath it.
        if (receipt) rows.splice(receipt.index + 1,0,receipt.controls);
        list.replaceChildren(...rows);
        if (first && rows.length) {
            root.scrollTop = Math.max(0, rows[cursor].offsetTop - root.clientHeight / 3);
            first = false;
        }
        restore?.focus({preventScroll:true});
        focusMore(focused?.queueMore);
    }
    function refresh() { queue.onQueueChange(); }
    const unsubscribe = queue.subscribe(render);
    document.addEventListener("visibilitychange", refresh);
    refresh();
    return () => {
        closed = true;
        root.removeEventListener("keydown",escape);
        document.removeEventListener("visibilitychange", refresh);
        unsubscribe();
        root.replaceChildren();
    };
}
