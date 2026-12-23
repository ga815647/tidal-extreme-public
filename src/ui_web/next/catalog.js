import {tr} from "./language.js?v=1";
const value = option => typeof option === "function" ? option() : option;
const pathId = id => typeof id === "string" ? /^[\w-]+$/.test(id) && id !== "0" : numericId(id);
export const numericId = id => (typeof id === "string" || Number.isSafeInteger(id)) &&
    /^[1-9]\d*$/.test(String(id));

// Validate before the NUC cache as well as at the injected provider boundary.
// A broken row must not become a cached empty discography or shift a song index.
export function validArtistRows(rows, albums) {
    return Array.isArray(rows) && rows.every(row => {
        if (!numericId(row?.id) || Object.hasOwn(row,"error") || row.ok === false || row.complete === false ||
            (Object.hasOwn(row,"source") && row.source !== "tidal")) return false;
        const name = albums ? row.name ?? row.title : row.title ?? row.name;
        if (albums) return typeof name === "string" && !!name.trim();
        return typeof name === "string" || (name == null &&
            (row.playable === false || row.available === false || row.unavailable === true));
    });
}

// Legacy rows can omit source. Reject the entire response on a mismatch:
// dropping a single foreign row would shift every subsequent queue index.
function checkSource(item) {
    if (item && Object.hasOwn(item, "source") && item.source !== "tidal")
        throw new Error("Unexpected catalog source");
}

function list(items) {
    if (!Array.isArray(items)) throw new Error("Invalid catalog response");
    items.forEach(checkSource);
    return items;
}

function track(item, originalIndex) {
    return {
        ...item, originalIndex, title:item?.title || item?.name || "",
        cover:item?.cover || item?.image_url || "", source:"tidal",
        playable:numericId(item?.id) && item.playable !== false &&
            item.available !== false && !item.unavailable
    };
}

function tracks(items) {
    return list(items).map(track);
}

function recommendations(items) {
    const seen = new Set();
    return list(items).filter(item => {
        if (!item?.name || !["Playlist","Album","Track"].includes(item.type)) return false;
        if (item.type === "Playlist" ? !pathId(item.id) : !numericId(item.id)) return false;
        const key = item.type + ":" + item.id;
        if (seen.has(key)) return false;
        seen.add(key);
        return true;
    }).map((item, index) => item.type === "Track" ? track(item,index) : item);
}

const collections = {
    album:["albumTracks", "album"], playlist:["playlistTracks", "playlist"],
    mix:["mixTracks", "mix"], trackRadio:["trackRadio", "radio/track"],
    artistRadio:["artistRadio", "radio/artist"]
};

// The URL describes the legacy payload. Only the injected provider chooses a transport.
// provider(feature, url, {signal, account}, timeoutMs) returns JSON or a Response.
export function createCatalog({provider, account, radioVisible, library}) {
    const enabled = () => !!value(account) && value(account) !== "logged-out";
    const radioEnabled = () => enabled() && value(radioVisible) === true;
    const sections = new Map();

    async function read({kind, id, query, section, refresh, shelf="mysongs",library:playlist}, signal) {
        const owner = value(account);
        const radio = ["radio","mix","trackRadio","artistRadio"].includes(kind);
        if (radio && !radioEnabled()) return {items:[], hidden:true};
        if (playlist && !library?.enabled()) throw Error("account_changed");
        if (library?.enabled() && (kind === "collection" || playlist)) {
            const data = await library.snapshot(shelf,playlist ? id : null,signal);
            check();
            return libraryRows(data,shelf,playlist ? id : null);
        }
        if (!enabled()) throw new Error("No catalog account");

        function check() {
            if (signal?.aborted || owner !== value(account) || (radio && !radioEnabled()))
                throw new DOMException("Expired catalog request", "AbortError");
        }
        async function get(feature, url, timeout = 15000) {
            check();
            const response = await provider(feature, url, {signal, account:owner}, timeout);
            check();
            const marker = response?.headers?.get("X-Tidal-Library-Account");
            if (marker && marker !== owner) throw new Error("Catalog account mismatch");
            if (response?.ok === false)
                throw Object.assign(new Error("Catalog unavailable"), {status:response.status});
            const data = typeof response?.json === "function" ? await response.json() : response;
            check();
            if (!data || data.error || data.ok === false) throw new Error("Catalog unavailable");
            checkSource(data);
            return data;
        }

        if (kind === "collection") {
            if (!["mysongs","myalbums","myartists","myplaylists"].includes(shelf)) throw Error("Unknown shelf");
            const rows = await get("collection", "/tidal/" + shelf + "?wait=1", 35000);
            if (shelf === "mysongs") return {items:tracks(rows)};
            const valid = shelf === "myplaylists" ? pathId : numericId;
            return {items:list(rows).filter(item => valid(item?.id))};
        }
        if (kind === "search") {
            if (!query?.trim()) return {items:[],playlists:[]};
            const {tracks:rows,playlists=[]} = await get("search", "/tidal/search?q=" +
                encodeURIComponent(query.trim()) + "&limit=30", 4500);
            return {items:tracks(rows),playlists:list(playlists).filter(item => pathId(item?.id))};
        }
        if (kind === "radio") {
            const home = await get("home", "/tidal/home", 5000);
            const shelf = list(home).find(s => String(s?.title).trim().replace(/\s+/g, " ")
                .toLowerCase() === "personal radio stations");
            return {items:list(shelf?.items || []).filter(item => pathId(item?.id) &&
                String(item.type).trim().toLowerCase() === "mix")};
        }
        if (kind === "genres") {
            const data = await get("categories", "/tidal/explore/categories" +
                (refresh ? "?refresh=1" : ""), 35000);
            return {items:list(data.categories).filter(c => c?.group === "genre" &&
                c.label && pathId(c.id) && c.id !== "featured")};
        }
        if (kind === "genre" && pathId(id) && id !== "featured") {
            const key = JSON.stringify([owner,id]);
            if (section && !sections.get(key)?.has(section)) throw new Error("Unknown section");
            const data = await get("category", "/tidal/explore/category?id=" + encodeURIComponent(id) +
                (section ? "&section=" + encodeURIComponent(section) : ""), 35000);
            checkSource(data.category);
            checkSource(data.section);
            if (data.category?.id !== id || (section && data.section?.id !== section))
                throw new Error("Wrong category");
            const items = recommendations(data.items);
            const more = section ? [] : list(data.sections || []).filter(s =>
                s?.title && /^[a-f0-9]{32}$/.test(s.more_id) && recommendations(s.items).length);
            check();
            if (!section) sections.set(key, new Set(more.map(s => s.more_id)));
            return {items, sections:more, title:data.section?.label || data.category.label};
        }
        if (kind === "artist" && numericId(id)) {
            const albums = section === "albums";
            const path = "/tidal/artist/" + id + (albums ? "/albums" : "");
            const rows = await get("artist", path, albums ? 30000 : 8000);
            if (!validArtistRows(rows,albums)) throw new Error("Invalid artist response");
            return {items:albums ? rows : tracks(rows)};
        }
        if (!Object.hasOwn(collections, kind) ||
            !(kind === "playlist" || kind === "mix" ? pathId(id) : numericId(id)))
            throw new Error("Invalid catalog route");
        const [feature, path] = collections[kind];
        const data = await get(feature, "/tidal/" + path + "/" + encodeURIComponent(id));
        if (data.complete === false) throw new Error("Incomplete collection");
        return {items:tracks(Array.isArray(data) ? data : data.tracks), title:data.title || data.name || data.playlist_name,
            artist:data.artist_name, artistId:data.artist_id, cover:data.collection_cover};
    }
    return {read, radioEnabled, account:() => value(account)};
}

// A scoped result contains only the requested collection rows. Keep even
// repeated, unavailable positions so queue and edit indices stay one-based on wire.
function libraryRows(data,shelf,key) {
    const {collection,issues=[],can_start:playable} = data;
    const library = data;
    if (!key && shelf === "myplaylists") {
        return {library,items:list(collection.playlists).map(p=>({...p,id:p.key,
            sub_title:Number.isSafeInteger(p.count) && p.count >= 0 ? p.count+tr(" 首", p.count === 1 ? " track" : " tracks") : ""}))};
    }
    const playlist = key && collection.playlists.find(p=>p.key === key);
    if (key && !playlist) throw Error("stale_revision");
    const kind = key ? "track" : {mysongs:"track",myalbums:"album",myartists:"artist"}[shelf];
    const rows = list(playlist ? playlist.tracks : collection[kind+"s"]);
    const items = rows.map((row,index)=>{
        if (!numericId(row.id) || playlist && row.position !== index+1) throw Error("invalid_request");
        const unavailable = issues.some(i=>i.id === row.id && (playlist ?
            i.playlist_key === key && i.position === index+1 : !i.playlist_key && i.kind === kind));
        const item = {...row,unavailable,playable};
        return kind === "track" ? track(item,index) : item;
    });
    return {items,library,playlist};
}
