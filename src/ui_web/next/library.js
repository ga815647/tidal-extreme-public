import {tr} from "./language.js?v=1";
// Online browsing reads one shelf at a time. Only the full refresh path
// can publish a complete collection for this host session.
import {configureLibrary} from "./library-edition.js?v=1";

const endpoint = "/api/settings/tidal-library";
const problems = {
    account_changed:tr("帳號已變更，請重新開啟設定。", "Account changed. Reopen Settings."),
    playlist_changed:tr("歌單已變更，請重新核對。", "Playlist changed. Check it again."),
    stale_revision:tr("歌單已變更，請離開後再進入收藏。", "Playlist changed. Reopen your collection."),
    busy:tr("其他操作進行中，請稍後再試。", "Another operation is in progress. Try again later."),
    missing_mapping:tr("無法確認歌單對應。", "Could not match the playlist."), playlist_not_editable:tr("無法確認歌單擁有權或版本。", "Could not verify playlist ownership or version."),
    library_choice_required:tr("請先到設定核對收藏。", "Check your collection in Settings first."), login_required:tr("請先重新登入。", "Sign in again first."),
    unauthorized:tr("授權已失效，請使用原帳號重新登入。", "Authorization expired. Sign back in with the original account."), market_changed:tr("帳號地區已變更。", "Account region changed."),
    timeout:tr("連線逾時", "Connection timed out"), unavailable:tr("TIDAL 已確認無法使用", "Unavailable on TIDAL"), missing_id:tr("缺少 ID", "Missing ID"),
    invalid_id:tr("ID 格式錯誤", "Invalid ID"), already_present:tr("歌單已經有這首歌曲。", "Already in this playlist."),
    storage_unavailable:tr("本機儲存無法使用。", "Local storage unavailable."), save_failed:tr("尚未成功儲存到本機。", "Could not save locally."),
    unresolved_playlist:tr("歌單有未解決的位置，請先核對。", "Check unresolved playlist positions first."),
    incomplete_page:tr("TIDAL 回覆缺頁，未確認完整收藏。", "TIDAL returned incomplete results. Collection unverified."), incomplete:tr("收藏資料不完整。", "Incomplete collection data."),
    read_failed:tr("無法讀取收藏。", "Could not read collection."), revision_changed:tr("讀取期間收藏已變更。", "Collection changed while loading."),
    availability_unknown:tr("未確認是否可用。", "Availability unknown."), availability_changed:tr("可用狀態已變更。", "Availability changed."),
    unsupported_metadata:tr("歌單資料無法保存，請修正後再核對。", "Could not save playlist data. Correct it and check again."),
    unsupported_operation:tr("TIDAL 不支援這項變更。", "TIDAL does not support this change."), unconfirmed:tr("未確認變更結果。", "Change unconfirmed."),
    request_failed:tr("未確認請求結果。", "Request unconfirmed."),
    invalid_request:tr("請確認輸入內容。", "Check your input."), rate_limited:tr("TIDAL 限制請求次數，請稍後再試。", "TIDAL rate limit reached. Try again later.")
};
const explain = key => Object.hasOwn(problems,key) ? problems[key] : key || tr("未能確認結果。", "Result unconfirmed.");
const kinds = {track:tr("歌曲", "Tracks"),album:tr("專輯", "Albums"),artist:tr("歌手", "Artists"),playlist:tr("歌單", "Playlists")};
function issueText(issue) {
    return [issue.playlist_key, issue.position && tr("第 ", "Track ")+issue.position+tr(" 首", ""),
        kinds[issue.kind], issue.id && "#"+issue.id, explain(issue.reason)].filter(Boolean).join(" · ");
}
const shelfNames = {mysongs:"tracks",myalbums:"albums",myartists:"artists",myplaylists:"playlists"};
const same = (a,b) => a.account === b.account && a.owner === b.owner;
const sameVersion = (a,b) => same(a,b) && a.mode === b.mode && a.revision === b.revision;
const changed = () => Error("account_changed");
const invalidScope = code => ["account_changed","market_changed","unauthorized",
    "library_choice_required","outside_session","login_required"].includes(code);
const stale = code => ["stale_revision","busy","account_changed","library_choice_required"].includes(code);

export function createLibrary({request,host,invalidate = ()=>{}}) {
    let session = new AbortController(), scope, state, image, entry, observed;
    const heartRevisions = new Map();
    const shelves = new Map(), opened = new Map();
    const removing = new Set();
    const pendingShelves = new Map(), listeners = new Set();
    function onFavorites(callback) {
        listeners.add(callback);
        return () => listeners.delete(callback);
    }
    let due = true, blocked = false, inspecting;
    let membershipRevision = -1;
    const enabled = () => host().enabled && (!!host().libraryStatus ||
        host().sessionHost && host().logged === false);
    const canPlay = () => !enabled() || host().logged && (state?.can_start ?? host().canStart) === true;
    const available = () => canPlay() || state?.status === "unbound";
    function reset() {
        session.abort();
        session = new AbortController();
        state = image = entry = inspecting = undefined;
        due = true;
        pendingShelves.clear();
        shelves.clear();
        opened.clear();
        edition.reset?.();
        heartRevisions.clear();
        removing.clear();
        membershipRevision = -1;
    }
    function observe() {
        const {enabled,account,logged,libraryStatus,libraryOwner,epoch,canStart} = host();
        const next = JSON.stringify([enabled,logged,account,libraryOwner,epoch]);
        const check = entry?.check;
        if (scope !== next) {
            const previous = scope;
            reset();
            scope = next;
            if (previous && enabled && (libraryStatus || !logged)) invalidate("mode");
        } else if (observed === "initial" && libraryStatus === "ready" && logged && canStart &&
            state?.status === "initial" && state.mode === "sync" && check?.info.mode === "sync" && same(state,check.info)) {
            // A heart receipt can advance this owner's revision before ready.
            // The host publishes ready before the first complete image arrives.
            check.ready = true;
        } else if (observed !== libraryStatus && !edition.busy?.() && (check?.ready || state?.status !== libraryStatus) &&
            ![observed,libraryStatus].every(s=>["ready","daily_failed"].includes(s))) {
            // A peer can invalidate the collection without changing the playback epoch.
            // Retire even the first status GET, before we have a revision.
            reset();
            invalidate("mode");
        }
        observed = libraryStatus;
    }

    function released(signal) {
        // A confirmed logout of a revoked account can replace the local
        // owner without changing logged_in, the account marker or epoch.
        if (signal !== session.signal) return;
        reset();
        invalidate(host().logged ? "logout" : "mode");
    }

    async function send(payload, custom, path = endpoint, pageSignal) {
        const {signal} = session;
        const identity = state && {account:state.account,owner:state.owner};
        if (payload && !identity) throw changed();
        const options = {signal:pageSignal ? AbortSignal.any([signal,pageSignal]) : signal,cache:"no-store"};
        if (custom) {
            path = custom.path;
            Object.assign(options,custom.options);
        } else if (payload) Object.assign(options,{method:"POST",headers:{"Content-Type":"application/json"},
            body:JSON.stringify({...payload,...identity})});
        let response,body;
        try {
            response = await request(path,options,payload ? 180000 : 15000);
            body = await response.json();
        } catch (error) {
            if (signal.aborted) throw changed();
            throw Error(error.name === "TimeoutError" ? "timeout" : "request_failed");
        }
        if (options.signal.aborted || payload && (!state || !same(identity,state))) throw changed();
        if (!response.ok || body?.ok !== true) throw Error(custom?.errors?.[response.status] || body?.error || "request_failed");
        return body;
    }
    function advanceShelves(body,change) {
        // A single acknowledged edit leaves the other favorite shelves intact.
        // A newly added ID still needs metadata before it can be listed.
        const own = change && body.revision === state.revision+1 && body.mode === state.mode &&
            state.status === "off_confirmed" && body.status === state.status;
        for (const [shelf,cached] of shelves) {
            if (!own || !cached.foreground) {
                shelves.delete(shelf);
                continue;
            }
            const prior = cached.body;
            let rows = prior.collection[shelf];
            if (shelf === change.type+"s") {
                const matches = row=>String(row.id) === change.id;
                if (change.favorite && !rows.some(matches)) {
                    shelves.delete(shelf);
                    continue;
                }
                if (!change.favorite) rows = rows.filter(row=>!matches(row));
            }
            cached.body = {...prior,revision:body.revision,collection:{[shelf]:rows}};
        }
    }
    function commit(body,kind,change) {
        if (!body.account || !body.owner || !Number.isSafeInteger(body.revision) ||
            host().logged && host().account !== body.account ||
            host().libraryOwner && host().libraryOwner !== body.owner ||
            !host().logged && !["unbound","reauth_required","login_required"].includes(body.status) ||
            state && !same(body,state)) throw changed();
        const older = state && body.revision < state.revision;
        if (!older && state && !sameVersion(state,body)) {
            advanceShelves(body,change);
            opened.clear();
        }
        if (body.collection) {
            for (const key of ["tracks","albums","artists","playlists"]) {
                if (!Array.isArray(body.collection[key])) throw Error("request_failed");
            }
            if ((body.mode === "off" || body.status === "initial") && !body.checked && body.collection_complete !== true) {
                // A partial online projection proves one edit. A newer edit to
                // another ID cannot supersede that receipt, only its page.
                if (change && change.type !== "playlist") {
                    const key = change.type+":"+change.id;
                    if (body.revision <= (heartRevisions.get(key) ?? membershipRevision)) return state;
                    heartRevisions.set(key,body.revision);
                } else if (older) return state;
                if (!older) {
                    // A deployment or owner change invalidates prior membership.
                    if (state.mode !== body.mode) {
                        kind = "mode";
                        membershipRevision = body.revision;
                        heartRevisions.clear();
                    }
                    state = image = {...body,collection_complete:false};
                }
                invalidate(kind,null,change);
                return state;
            }
        }
        if (older) return state;
        if (body.collection) {
            image = body;
        } else if (state && (state.mode !== body.mode || state.can_start !== body.can_start ||
                   body.revision > state.revision)) {
            image = undefined;
            kind = "mode";
        }
        if (body.collection || kind === "mode" && !body.pending_mode) {
            membershipRevision = body.revision;
            heartRevisions.clear();
        }
        state = body;
        invalidate(kind,body,change);
        return body;
    }
    async function inspect() {
        const owner = session;
        const info = await send();
        if (owner !== session) throw changed();
        return commit(info,"state");
    }
    async function post(payload,custom) {
        const owner = session;
        try { return await send(payload,custom); }
        catch (error) {
            if ((stale(error.message) || edition.stale?.(error.message)) && owner === session) {
                edition.reset?.();
                await inspect().catch(statusError=>{
                    if (payload.action === "refresh" && invalidScope(statusError.message)) throw statusError;
                });
            }
            throw error;
        }
    }
    function enterCollection() {
        // Always ask this owner for its current RAM revision. A quick return
        // may join an outstanding check, never reuse a completed verification.
        const job = entry = {check:entry?.check};
        job.first = (async ()=>{
            const body = await send(null,null,endpoint+"/collection");
            if (entry !== job) return;
            if (body.collection && (body.mode !== "sync" || !body.can_start ||
                !["ready","daily_failed"].includes(body.status) || body.collection_complete !== true ||
                body.checked !== false)) throw changed();
            const info = commit(body,"state");
            if (!available()) throw Error(info.status === "reauth_required" ? "unauthorized" :
                info.status === "login_required" ? "login_required" : "library_choice_required");
            // An edit can have supplied a newer image before this GET arrived.
            // Keep it visible while the foreground check finishes.
            job.ram = !!body.collection && !!image && info.mode === "sync";
            // Online and unbound still wait for this entry's request. Only a
            // matching complete result is usable on a transient failure.
            if ((body.mode === "off" && body.can_start || body.mode === "local" && body.storage_available) &&
                image?.collection_complete === true && sameVersion(body,image)) job.fallback = image;
            const {account,owner,mode,revision} = info;
            return {account,owner,mode,revision};
        })();
        job.done = job.first.then(async info=>{
            if (entry !== job) return;
            if (info.mode === "off" && state.status === "off_confirmed") return;
            const other = job.check?.info;
            if (!other || !sameVersion(info,other))
                job.check = {info,response:post({action:"refresh"})};
            const result = await job.check.response;
            if (job.check.ready && (result.status !== "ready" || result.mode !== "sync" ||
                result.can_start !== true || result.checked !== true || result.collection_complete !== true)) throw changed();
            if (entry === job) commit(result,"refresh");
        }).catch(error=>{
            if (entry !== job) return;
            job.error = error;
            const fallback = image && image === job.fallback && sameVersion(image,state) &&
                ["busy","request_failed","timeout"].includes(error.message);
            if (!(job.ram || fallback) || !available() || invalidScope(error.message))
                image = undefined;
            // A ready snapshot's reason can belong to a previous favorite edit.
            // A peer already checking the same library is not a sync failure.
            else if (image) image = {...image,checked:false,reason:error.message,refreshFailed:error.message !== "busy"};
        }).finally(()=>{ job.check = job.fallback = undefined; });
        return job.done;
    }
    function background() {
        due = blocked = true;
    }
    async function foreground(snapshot) {
        blocked = ["decode","decoding"].includes(snapshot.pending?.stage);
        if (!due || blocked || !enabled() || !host().logged || !host().account ||
            !host().libraryOwner || !host().canStart || !canPlay()) return;
        if (inspecting) return;
        const owner = session;
        // Include reads that finish while we obtain the owner's revision.
        const job = inspecting = new Map(pendingShelves);
        try {
            await inspect();
        } catch {
            // Leave the last same-owner image intact. Never poll on song changes.
            return;
        } finally {
            if (inspecting === job) {
                if (!blocked) due = false;
                inspecting = undefined;
            }
        }
        if (session !== owner || blocked || !available()) return;
        const reads = ["mysongs","myalbums","myartists"].map(tab=>readShelf(null,tab,null,null,job));
        const results = await Promise.allSettled(reads);
        if (owner !== session || state?.status !== "off_confirmed") return;
        // A later foreground can replace one shelf while sharing another
        // pending request, without changing the local edit revision.
        const isCurrent = body => owner === session && body?.shelf_complete &&
            shelves.get(body.shelf)?.body === body && sameVersion(body,state);
        const updated = results.map(r=>r.value).filter(isCurrent);
        if (updated.length) for (const listener of listeners) listener(updated,isCurrent);
    }
    async function readShelf(job, tab, key, signal, refresh) {
        const shelf = key ? "playlist" : shelfNames[tab];
        if (!shelf || typeof shelf !== "string") throw Error("invalid_request");
        const favorite = !["playlists","playlist"].includes(shelf);
        const info = state, field = key ? "playlists" : shelf;
        const prior = shelves.get(shelf);
        const current = () => (refresh || entry === job) && !signal?.aborted && state && sameVersion(state,info) && available();
        if (!current()) throw changed();
        if (key) opened.delete(key);
        if (favorite && !refresh && prior?.foreground) return prior.body;
        let pending = pendingShelves.get(shelf) || refresh?.get(shelf);
        if (!pending || !sameVersion(info,pending.info)) {
            // A page can leave while a controller still needs the same result.
            const read = send({action:"shelf",shelf,revision:info.revision,...(key && {key})},
                null,endpoint,favorite ? undefined : signal);
            pending = {info,read};
            if (favorite) {
                pendingShelves.set(shelf,pending);
                inspecting?.set(shelf,pending);
            }
        }
        if (refresh) {
            pending.foreground = true;
            if (prior && pending.published === prior.body) prior.foreground = true;
        }
        let body;
        try {
            body = await pending.read;
        } catch (error) {
            if (!current()) throw changed();
            if (error.message === "stale_revision") await inspect();
            throw error;
        } finally {
            if (pendingShelves.get(shelf) === pending) pendingShelves.delete(shelf);
        }
        if (!current() || !sameVersion(body,info) || body.shelf !== shelf || body.status !== info.status ||
            !body.can_start || body.collection_complete !== false || typeof body.shelf_complete !== "boolean" ||
            !Array.isArray(body.collection?.[field]) || key && body.collection.playlists[0]?.key !== key)
            throw changed();
        if (key) {
            if (body.shelf_complete) opened.set(key,body.collection.playlists[0]);
        } else if (!pending.published) {
            if (body.shelf_complete) shelves.set(shelf,{body,foreground:pending.foreground});
            else if (prior && sameVersion(prior.body,body) &&
                ["read_failed","request_failed","incomplete_page","timeout","busy","rate_limited"].includes(body.reason) &&
                prior.body.collection[field].length > body.collection[field].length)
                body = {...prior.body,shelf_complete:false,reason:body.reason,page:body.page,previous:true};
            pending.published = body;
            invalidate("shelf",body);
        }
        return pending.published || body;
    }
    async function searchShelves(active,signal) {
        const job = entry, collection = {};
        const results = await Promise.allSettled(Object.entries(shelfNames).map(([tab,name]) =>
            active.shelf === name ? active : readShelf(job,tab,null,signal)));
        if (signal.aborted || job !== entry || !state || !sameVersion(active,state)) throw changed();
        for (const {value} of results) {
            if (value?.shelf_complete) Object.assign(collection,value.collection);
        }
        if (collection.playlists) collection.playlists = collection.playlists.map(row=>{
            const detail = opened.get(row.key);
            return detail && detail.name === row.name && detail.tracks.length === row.count ?
                {...row,tracks:detail.tracks} : row;
        });
        return collection;
    }
    async function snapshot(tab,key,signal) {
        if ((!entry || entry.error) && host().libraryStatus === "off_confirmed") enterCollection();
        const job = entry;
        await job?.first;
        if (!job?.ram) await job?.done;
        if (entry !== job) throw changed();
        if (job && !job.error && state?.mode === "off" && state.status === "off_confirmed")
            return readShelf(job,tab,key,signal);
        if (!image || !available()) throw entry?.error || Error(available() ? "stale_revision" : "library_choice_required");
        // A successful edit remounts the shelf with a new image while this
        // same visit may still be waiting for a newer result from another phone.
        return job?.ram && job.check && image.mode === "sync" ? {...image,checked:false,checking:true} : image;
    }
    function artistArtwork(account,id) {
        const source = shelves.get("artists")?.body || image;
        if (!enabled() || !source || source.account !== account) return;
        const row = source.collection.artists.find(item=>item?.id === id ||
            Number.isSafeInteger(item?.id) && String(item.id) === id);
        if (row && (!Object.hasOwn(row,"source") || row.source === "tidal")) return row.image_url || row.cover;
    }
    async function edit(change) {
        if (!state && change.type === "playlist") throw Error("stale_revision");
        if (!state) await inspect();
        if (!available()) throw Error("library_choice_required");
        if (change.type === "playlist" && ["delete","unfollow"].includes(change.op)) {
            const {key,revision} = change, owner = session;
            if (!host().logged || revision !== state.revision) throw Error("stale_revision");
            if (removing.has(key)) throw Error("busy");
            removing.add(key);
            try {
                // Keep this image on failure. Only a new Collection visit may
                // reconcile an uncertain write, never an automatic retry.
                const result = await send({...change,action:"edit"});
                if (result.mode !== state.mode || result.revision <= revision ||
                    !(result.collection_complete === true || change.ticket && result.removed_key === key) ||
                    !Array.isArray(result.collection?.playlists) ||
                    result.collection.playlists.some(p=>p.key === key)) throw Error("unconfirmed");
                const latest = commit(result,"edit",change);
                // A newer local image may already exist. The confirmed remote
                // deletion still retires its catalog ID, distinct from the key.
                if (change.op === "delete") invalidate("deleted",result);
                // A later complete image can arrive first via a heart edit.
                // Retire history only if that image still excludes this key.
                if (latest.revision > result.revision && image?.collection_complete === true &&
                    sameVersion(latest,image) && !image.collection.playlists.some(p=>p.key === key))
                    invalidate("edit",null,change);
            } finally {
                if (session === owner) removing.delete(key);
            }
            return;
        }
        const result = await post({...change,action:"edit"});
        commit(result,"edit",change);
    }
    const api = {observe,enabled,canPlay,inspect,background,foreground,onFavorites,enterCollection,snapshot,searchShelves,edit,
        explain,issueText,artistArtwork,current:()=>state,settled:()=>entry?.done,scope:()=>session.signal,released,dispose:reset,
        removing:key=>removing.has(key)};
    const edition = configureLibrary(api,{post,commit,endpoint});
    api.mount = options=>edition.mount?.(options);
    return api;
}
