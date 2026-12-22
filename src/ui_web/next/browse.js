import { numericId } from "./catalog.js?v=7";

function node(tag, style, text) {
    const el = document.createElement(tag);
    if (style) el.className = style;
    if (text) el.textContent = text;
    return el;
}

function button(label, action, style, text = label) {
    const el = node("button", style, text);
    el.type = "button";
    el.setAttribute("aria-label", label);
    el.addEventListener("click", action);
    return el;
}

function validArt(url) {
    return typeof url === "string" && (/^https:\/\/(?:resources|images)\.tidal\.com\//.test(url) ||
        (/^\/ui_web\/[\w./-]+$/.test(url) && !url.includes("..")));
}

function art(url, fallback) {
    const frame = node("span", "b-art");
    if (validArt(url)) {
        const img = node("img");
        img.alt = "";
        img.loading = "lazy";
        img.referrerPolicy = "no-referrer";
        img.addEventListener("load", () => frame.classList.add("has-art"), {once:true});
        img.addEventListener("error", () => {
            if (fallback !== url && validArt(fallback)) {
                img.src = fallback;
                fallback = undefined;
            } else frame.replaceChildren();
        });
        img.src = url;
        frame.append(img);
    }
    return frame;
}

// A shared provider placeholder is not artwork for either genre.
function genreArtwork(items) {
    const seen = new Set(), unique = new Set();
    for (const {image_url:url} of items) {
        if (typeof url !== "string" ||
            !/^https:\/\/resources\.tidal\.com\/images\/[a-fA-F0-9]{8}(?:\/[a-fA-F0-9]{4}){3}\/[a-fA-F0-9]{12}\/320x320\.jpg$/.test(url)) continue;
        if (seen.has(url)) unique.delete(url);
        else unique.add(url);
        seen.add(url);
    }
    return unique;
}

const labels = {radio:"個人電台", genres:"探索曲風", search:"搜尋", artist:"歌手", album:"專輯", collection:"我的收藏",
    playlist:"歌單", genre:"曲風", mix:"Mix", trackRadio:"歌曲電台", artistRadio:"歌手電台"};
const filters = {all:"全部", playlist:"歌單", album:"專輯", track:"單曲"};
const unavailable = item => item.playable === false || item.available === false || item.unavailable;

const fold = value => (value || "").normalize("NFKD").toLowerCase()
    .replace(/(\p{Script=Latin})\p{M}+/gu,"$1").normalize("NFC").replace(/\s+/g," ").trim();
const named = (item,query) => fold(item.title || item.name).includes(query);
const credited = (item,query) => named(item,query) || fold(item.artist).includes(query);
const collectionShelves = [["mysongs","歌曲","tracks"],["myalbums","專輯","albums"],
    ["myartists",labels.artist,"artists"],["myplaylists","歌單","playlists"]];

// The four arrays are already present in one RAM image. Only the active shelf
// needs display rows. Its checked catalog items follow the snapshot's order.
function collectionMatches({items,library:{collection}},shelf,query) {
    const rows = [], counts = [];
    for (const [id,,key] of collectionShelves) {
        const matches = id === "mysongs" || id === "myalbums" ? credited : named;
        let count = 0;
        collection[key].forEach((item,index)=>{
            const hits = id === "myplaylists" && item.tracks?.filter(track=>credited(track,query)).length;
            if (!hits && !matches(item,query)) return;
            if (id === shelf) {
                const row = items[index];
                // A filtered favorites queue has its own contiguous positions.
                rows.push(id === "mysongs" ? {...row,originalIndex:count} :
                    hits ? {...row,hits} : row);
            }
            count++;
        });
        counts.push(count);
    }
    return {rows,counts};
}

// Each history entry owns its query, filter and return position. The host owns
// the stack, its scrolling root, and remounting on account changes.
export function mountBrowse(root, {route = {kind:"radio"}, catalog, navigate, queueAction, playback, favorites, library}) {
    const {kind} = route;
    const localSearch = route.collectionSearch;
    let shelfData, removal, composing = false;
    const shelfCounts = [];
    const owner = catalog.account?.();
    let controller, timer, disposed = false, unsubscribe, closeMenu, restored = false;
    const current = () => !disposed && catalog.account?.() === owner;
    const page = node("div", "next-browse");
    const top = node("div", "b-head");
    const content = node("div");
    const albums = kind === "artist" ? node("section") : null;
    let albumReturn;
    const status = node("p", "b-status");
    status.setAttribute("role", "status");
    const targets = new Map();
    const detail = !["radio","genres","search","collection"].includes(kind);
    let collectionTitle = route.library ? undefined : route.title;
    const title = node("h2", "", route.library || ["album","artist"].includes(kind) ? labels[kind] :
        route.title || labels[kind]);
    const count = node("small");
    if (detail) top.append(button("返回清單", () => navigate({kind:"back"}), "b-back", "‹"));
    top.append(title, count);
    page.append(top);
    root.replaceChildren(page);
    root.scrollTop = 0;

    function remember(key, control) {
        control.dataset.focusKey = key;
        targets.set(key, control);
        control.addEventListener("focus", () => { route.focusKey = key; });
        return control;
    }
    function go(next, key) {
        if (!current()) return;
        route.focusKey = key;
        route.scrollTop = root.scrollTop;
        if (library?.enabled() && ["album","artist","playlist"].includes(next.kind) &&
            (kind === "collection" || route.collectionShelf)) next.collectionShelf = route.collectionShelf || route.shelf;
        navigate(next);
    }
    function restore() {
        restored = true;
        targets.get(route.focusKey)?.focus({preventScroll:true});
        root.scrollTop = route.scrollTop || 0;
    }
    function message(text, loading = false) {
        status.textContent = text;
        status.setAttribute("aria-busy",String(loading));
    }

    let selection;
    function markSelection(next) {
        selection?.button?.setAttribute("aria-busy","false");
        selection = next;
        selection?.button?.setAttribute("aria-busy","true");
    }
    async function play(track, collection, button) {
        if (!current() || !track.playable) return;
        const signal = controller.signal;
        const index = collection ? track.originalIndex : 0;
        const context = kind === "collection" ?
            {type:"mysongs", id:"mysongs", title:"收藏歌曲"} : collection ?
            {type:kind, id:route.library && !/^[\w-]+$/.test(route.id) ? "playlist" : String(route.id),
                title:collectionTitle || title.textContent} :
            {type:"track", id:String(track.id), title:track.title};
        message("");
        // The same row may be tapped twice before the first reply.
        const request = {button};
        markSelection(request);
        try {
            await queueAction({kind:collection ? "collection" : "single", tracks:collection || [track],
                index, context});
        } catch (error) {
            if (selection === request && current() && !signal.aborted) message(error?.code === "conflict" ?
                "佇列已變更，請重新選擇。" : error?.code === "invalidQueue" ?
                "曲目資料有誤，未變更播放佇列。" : "播放結果尚未確認，請查看現播。");
        } finally {
            if (selection === request) markSelection(null);
        }
    }

    function queueOptions(tracks,opener) {
        const {target,queueIndex:cursor,queueVersion:version} = playback.get();
        const {signal} = controller;
        const options = node("div","b-queue");
        const active = () => current() && !signal.aborted && !localSearch?.scope.aborted &&
            options.isConnected !== false;
        async function choose(kind,control) {
            if (!active() || control.disabled) return;
            // Retain both hit areas until the user reopens the menu.
            for (const option of options.children) option.disabled = true;
            opener.focus({preventScroll:true});
            control.setAttribute("aria-busy","true");
            let result;
            try {
                await queueAction({kind,tracks,target,cursor,version},active);
                result = kind === "append" ? "已加到佇列末尾" : "已排到下一首";
                if (kind === "insertNext" && playback.get()?.repeat === "one") result += "\n單曲循環中";
            } catch (error) {
                result = error.code === "emptyQueue" ? "請先選一首歌播放。" :
                    error.code === "pendingQueue" ? "換曲中，請稍後重新選擇。" :
                    error.code === "conflict" ? "佇列已變更，請重新選擇。" :
                    error.code === "invalidQueue" ? "曲目資料有誤，未變更佇列。" :
                    "結果尚未確認，請查看「接下來」。";
            }
            if (!active()) return;
            control.setAttribute("aria-busy","false");
            control.setAttribute("aria-label",result);
            control.textContent = result;
        }
        for (const [kind,label] of [["insertNext","下一首播放"],["append","加到佇列末尾"]]) {
            const control = button(label,()=>choose(kind,control));
            control.setAttribute("aria-live","polite");
            options.append(control);
        }
        return options;
    }

    function radioLinks(holder, track, opener, seed = false) {
        if (!catalog.radioEnabled?.()) return;
        for (const [type, id, name] of [["trackRadio",track.id,track.title],
            ["artistRadio",track.artist_id ?? track.artistId,track.artist]]) {
            if (!numericId(id)) continue;
            const label = labels[type];
            const target = opener || type;
            const link = button(label, () => go({kind:type,id:String(id),
                title:name ? name + " · " + label : label}, target), seed ? "b-link" : "", "");
            if (!opener) remember(target, link);
            link.append(node("span", "", label));
            if (seed && name) link.append(node("small", "", name));
            holder.append(link);
        }
    }

    function trackRow(track, collection, position) {
        const row = node("div", "b-row");
        const name = track.title || "無標題";
        const key = "track-" + track.originalIndex + "-" + track.id;
        const start = remember(key, button("播放 " + name, e => play(track, collection, e.currentTarget), "b-link", ""));
        start.disabled = !track.playable;
        const copy = node("span", "b-copy");
        const credit = track.playable ? track.artist || track.artists?.[0]?.name || track.sub_title : "無法播放";
        const place = position && "第 " + position + " 首";
        if (place) start.setAttribute("aria-description",place);
        copy.append(node("strong", "", name), node("small", "",[place,credit].filter(Boolean).join(" · ")));
        start.append(art(track.cover), copy);
        const d = Math.floor(track.duration);
        if (Number.isFinite(d) && d > 0)
            start.append(node("small", "b-time", Math.floor(d / 60) + ":" + String(d % 60).padStart(2,"0")));
        row.append(start);

        const moreKey = "more-" + key;
        const menu = node("div", "b-actions");
        if (favorites?.enabled() && numericId(track.id)) menu.append(favorites.button("track",track.id));
        for (const [type,id,text] of [["artist",track.artist_id ?? track.artistId,track.artist],
            ["album",track.album_id ?? track.albumId,track.album]]) {
            if (numericId(id)) menu.append(button("前往" + labels[type],
                () => go({kind:type,id:String(id),title:text}, moreKey)));
        }
        radioLinks(menu, track, moreKey);
        if (menu.children.length || track.playable) {
            const slot = node("div", "b-menu");
            const more = remember(moreKey, button("更多 " + name, () => {
                const open = slot.children.length;
                closeMenu?.();
                if (open) return;
                more.focus({preventScroll:true});
                const heart = menu.querySelector?.("[data-favorite]");
                if (heart) favorites.bind(heart,track.id);
                const choices = [...menu.children];
                if (track.playable) menu.append(queueOptions([track],more));
                slot.append(menu);
                more.setAttribute("aria-expanded", "true");
                slot.scrollIntoView?.({block:"nearest"});
                closeMenu = () => {
                    slot.replaceChildren();
                    menu.replaceChildren(...choices);
                    more.setAttribute("aria-expanded", "false");
                    closeMenu = null;
                    more.focus({preventScroll:true});
                };
            }, "b-more", "⋯"));
            more.setAttribute("aria-expanded", "false");
            row.append(more, slot);
        }
        content.append(row);
    }

    function link(item, type, genreImages) {
        const key = type + "-" + item.id;
        const title = item.name || item.label || item.title;
        const name = title || (kind === "collection" ? "無標題" : labels[type]);
        const tile = type === "mix" || type === "genre";
        const playlist = kind === "collection" && type === "playlist";
        const el = remember(key, button(name, () => go({kind:type, id:String(item.id),
            title:kind === "collection" ? title : name,...(playlist && library?.enabled() && {library:true}),
            ...(playlist && item.hits && {collectionSearch:{...localSearch}})}, key),
            tile ? "b-tile b-" + type : "b-link b-row", ""));
        el.disabled = !!unavailable(item);
        if (type === "genre") {
            el.append(node("strong", "", name));
            if (genreImages.has(item.image_url)) el.append(art(item.image_url));
            return el;
        }
        const copy = node("span", "b-copy");
        copy.append(node("strong", "", name));
        const subtitle = el.disabled ? "無法播放" : playlist && item.hits ? item.hits+" 首符合" :
            item.sub_title || item.artist || (kind === "search" && item.creator);
        if (playlist && item.hits) el.setAttribute("aria-description",subtitle);
        if (subtitle && !(kind === "collection" && type === "artist")) copy.append(node("small", "", subtitle));
        const fallback = playlist || kind === "search" ? item.image_fallback_url : undefined;
        el.append(art(item.image_url || item.cover || fallback, fallback));
        if (type !== "mix" && kind !== "collection")
            el.append(node("small", "", labels[type]));
        el.append(copy);
        return el;
    }

    function collectionHeader() {
        const label = "搜尋我的收藏";
        const lens = node("span","b-lens");
        lens.setAttribute("aria-hidden","true");
        if (!localSearch) {
            const open = button(label,()=>{
                if (!current()) return;
                route.focusKey = "find";
                navigate({kind,shelf:route.shelf,collectionSearch:{scope:library.scope(),text:""}});
            },"b-find","");
            open.append(lens);
            top.append(open);
            if (route.focusKey === "find") open.focus({preventScroll:true});
            return;
        }
        const field = node("div","b-search");
        const input = node("input");
        input.type = "search";
        input.autocomplete = "off";
        input.spellcheck = false;
        input.placeholder = label;
        input.setAttribute("aria-label",label);
        input.value = localSearch.text;
        function change() {
            if (!current() || composing || localSearch.text === input.value) return;
            localSearch.text = input.value;
            route.scrollTop = root.scrollTop = 0;
            if (shelfData) render(shelfData);
        }
        input.addEventListener("focus",()=>{ route.focusKey = null; });
        input.addEventListener("compositionstart",()=>{ composing = true; });
        input.addEventListener("compositionend",()=>{ composing = false; change(); });
        input.addEventListener("input",event=>{ if (!event.isComposing) change(); });
        field.append(lens,input,button("清空搜尋",()=>{
            composing = false;
            input.value = "";
            change();
            input.focus();
        },"",""));
        top.replaceChildren(field,button("關閉收藏搜尋",()=>navigate({kind:"back"}),"b-cancel","取消"));
        if (!localSearch.text && !route.focusKey) input.focus({preventScroll:true});
    }

    function collectionTabs() {
        const group = node("div", "b-filters");
        group.classList.add("b-shelves");
        group.setAttribute("role", "group");
        group.setAttribute("aria-label", "收藏類別");
        const shelves = library?.enabled() ? collectionShelves : collectionShelves.filter(([id])=>id !== "myartists");
        const selected = () => shelves.findIndex(([id]) => id === route.shelf);
        if (selected() < 0) route.shelf = "mysongs";
        const mark = () => group.style.setProperty("--shelf", String(selected()));
        mark();
        for (const [shelf,label] of shelves) {
            const tab = button(label, () => {
                if (!current() || route.shelf === shelf) return;
                const previous = selected();
                route.shelf = shelf;
                mark();
                route.scrollTop = root.scrollTop = 0;
                route.focusKey = null;
                for (const option of group.children) option.setAttribute("aria-pressed",String(option === tab));
                load(Math.sign(selected() - previous));
            });
            tab.setAttribute("aria-pressed",String(shelf === route.shelf));
            if (localSearch) {
                const number = node("small");
                number.id = "matches-" + shelf;
                tab.setAttribute("aria-describedby",number.id);
                shelfCounts.push(number);
                tab.replaceChildren(node("span","",label),number);
            }
            group.append(tab);
        }
        page.append(group);
    }

    function searchResults(data) {
        const {items,playlists} = data;
        title.textContent = "搜尋結果";
        if (!items.length && !playlists.length) return message("找不到歌曲或歌單，試試其他關鍵字。");
        if (!items.length) route.filter = "playlist";
        else if (!playlists.length || !route.filter) route.filter = "track";
        const group = node("div","b-filters");
        group.setAttribute("role","group");
        group.setAttribute("aria-label","搜尋類別");
        for (const [type,label,size] of [["track","歌曲",items.length],["playlist","歌單",playlists.length]]) {
            const key = "filter-" + type;
            const control = remember(key, button(label, () => {
                if (!current() || route.filter === type) return;
                route.filter = type;
                route.focusKey = key;
                route.scrollTop = 0;
                render(data);
            }, "", label + " " + size));
            control.disabled = !size;
            control.setAttribute("aria-pressed",String(type === route.filter));
            control.setAttribute("aria-description",String(size));
            group.append(control);
        }
        content.append(group);
        if (route.filter === "playlist") playlists.forEach(item => content.append(link(item,"playlist")));
        else items.forEach(item => trackRow(item));
    }

    function genre(data) {
        const options = node("div", "b-filters");
        const types = new Set(data.items.map(i => i.type.toLowerCase()));
        if (!types.has(route.filter)) route.filter = "all";
        for (const [type,label] of Object.entries(filters)) {
            if (type !== "all" && !types.has(type)) continue;
            const key = "filter-" + type;
            const control = remember(key, button(label, () => {
                route.filter = type;
                route.focusKey = key;
                route.scrollTop = 0;
                render(data);
            }));
            control.setAttribute("aria-pressed", String(type === route.filter));
            options.append(control);
        }
        if (types.size) content.append(options);
        else message("這個曲風暫無推薦，請返回重選。");
        for (const item of data.items) {
            const type = item.type.toLowerCase();
            if (route.filter !== "all" && type !== route.filter) continue;
            if (type === "track") trackRow(item);
            else content.append(link(item,type));
        }
        for (const s of data.sections || []) {
            if (route.filter !== "all" && !s.items.some(i => i?.type?.toLowerCase() === route.filter)) continue;
            const key = "section-" + s.more_id;
            content.append(remember(key, button("更多 " + s.title, () => go({kind,id:route.id,
                title:s.title,section:s.more_id,filter:route.filter},key))));
        }
    }

    function detailOptions(actions,{playlist = {},library:snapshot},tracks) {
        const {owned,key,name} = playlist;
        const op = owned ? "delete" : "unfollow";
        const canRemove = kind === "playlist" && route.library && typeof owned === "boolean" &&
            snapshot.can_start && ["ready","off_confirmed"].includes(snapshot.status) && snapshot.capabilities?.[op];
        if (!canRemove && !tracks) return;
        const scope = canRemove && library.scope();
        const slot = node("div","b-menu");
        async function submit(event) {
            if (!current() || scope.aborted || !event.currentTarget.isConnected || more.disabled) return;
            closeMenu();
            more.disabled = true;
            removal = {text:owned ? "正在刪除歌單…" : "正在取消收藏…",busy:true};
            message(removal.text,true);
            try {
                await library.edit({type:"playlist",key,op,revision:snapshot.revision,...(owned && {confirm:true})});
            } catch (error) {
                if (!current() || scope.aborted) return;
                removal = {text:library.explain(error.message)+" 請重新進入收藏核對。"};
                message(removal.text);
            }
        }
        function confirmDelete() {
            // The installed player can run inside a frame without allow-modals.
            const warning = node("p","","確定要從 TIDAL 刪除整份歌單「"+(name || "無標題")+"」嗎？");
            warning.id = "playlist-delete-warning";
            const controls = node("div","b-actions");
            const cancel = button("取消",closeMenu);
            const confirm = button("確認刪除",submit);
            for (const control of [cancel,confirm]) control.setAttribute("aria-describedby",warning.id);
            controls.append(cancel,confirm);
            slot.replaceChildren(warning,controls);
            cancel.focus();
        }
        const more = button(labels[kind]+"選項",()=>{
            const open = slot.children.length;
            closeMenu?.();
            if (open) return;
            if (tracks) {
                slot.append(queueOptions(tracks,more));
                if (route.collectionSearch) slot.append(node("small","","整份歌單，共 "+tracks.length+" 首"));
            }
            if (canRemove) slot.append(owned ? button("刪除歌單",confirmDelete) : button("取消收藏",submit));
            more.setAttribute("aria-expanded","true");
            closeMenu = ()=>{
                slot.replaceChildren();
                more.setAttribute("aria-expanded","false");
                closeMenu = null;
                more.focus({preventScroll:true});
            };
            slot.querySelector?.("button")?.focus({preventScroll:true});
            slot.scrollIntoView?.({block:"nearest"});
        },"b-more","⋯");
        more.disabled = !!removal;
        more.setAttribute("aria-expanded","false");
        actions.append(more,slot);
    }

    function details(data) {
        const {items} = data;
        const artist = kind === "artist";
        collectionTitle ||= data.title;
        if (artist || kind === "album") {
            const header = node("div", artist ? "b-hero" : "b-album");
            const text = node("div");
            const snapshot = playback.get();
            const now = snapshot?.source === "tidal" ? snapshot.track : null;
            if (String(now?.[kind + "Id"]) === String(route.id)) collectionTitle ||= now[kind];
            const matching = items.find(t => String(t[kind + "_id"]) === String(route.id));
            collectionTitle ||= matching?.[kind];
            text.append(node("h3", "", collectionTitle || labels[kind]));
            if (!artist && numericId(data.artistId)) {
                text.append(remember("artist", button(data.artist || "前往歌手", () =>
                    go({kind:"artist",id:String(data.artistId),title:data.artist},"artist"))));
            }
            const cover = artist ? library?.artistArtwork(owner,String(route.id)) : data.cover || items[0]?.cover;
            header.append(art(cover),text);
            content.append(header);
        }
        const actions = node("div", "b-actions");
        // Legacy queue metadata is keyed by ID. Never collapse two conflicting rows.
        const availability = new Map();
        const conflict = items.some(item => {
            const key = String(item.id);
            if (availability.has(key)) return availability.get(key) !== item.playable;
            availability.set(key,item.playable);
            return false;
        });
        if (conflict) {
            message("同一首歌的可播狀態不一致，暫時無法整批播放。");
        }
        const start = !conflict && items.find(item => item.playable);
        const query = route.library && fold(route.collectionSearch?.text);
        const found = query && items.filter(track=>credited(track,query));
        // A refresh may remove the last song hit while the name still matches.
        const matches = found && (found.length || !named(data.playlist,query)) ? found : null;
        if (matches) {
            count.textContent = matches.length+" 首符合";
            actions.append(button("顯示全部",()=>{
                delete route.collectionSearch;
                route.scrollTop = 0;
                render(data);
            }));
        } else if (start) actions.append(button("播放全部", () => play(start,items), "b-play"));
        if (kind === "album" && favorites?.enabled()) actions.append(favorites.button("album",route.id));
        if (["album","playlist","mix"].includes(kind)) detailOptions(actions,data,start && items);
        if (artist && favorites?.enabled() && library?.enabled())
            actions.append(favorites.button("artist",route.id));
        if (artist) radioLinks(actions,{artistId:route.id,artist:collectionTitle});
        content.append(actions);
        if (artist && items.length) content.append(node("h3","","熱門歌曲"));
        if (!items.length) message("目前沒有歌曲。");
        (matches || items).forEach(track => trackRow(conflict ? {...track, playable:false} : track,
            items, matches && track.position));
    }

    // The discography has its own lifetime within the page. Never rebuild
    // song controls or replace a playback notice when the albums settle.
    async function loadAlbums(signal) {
        const notice = node("p","b-status","正在載入專輯…");
        notice.setAttribute("role","status");
        notice.setAttribute("aria-busy","true");
        albums.replaceChildren(node("h3","","專輯"),notice);
        albums.dataset.artistAlbums = "loading";
        const data = await catalog.read({kind:"artist",id:route.id,section:"albums"},signal).catch(()=>null);
        if (!current() || signal.aborted) return;
        notice.setAttribute("aria-busy","false");
        if (!data) {
            notice.textContent = "無法載入專輯，請稍後再試。";
            const retry = button("重試專輯",()=>{
                if (!current() || signal.aborted || retry.disabled) return;
                retry.disabled = true;
                loadAlbums(signal);
            });
            albums.append(retry);
            albums.dataset.artistAlbums = "error";
            return;
        }
        notice.textContent = data.items.length ? "" : "目前沒有專輯。";
        data.items.forEach(album=>albums.append(link(album,"album")));
        albums.dataset.artistAlbums = data.items.length ? "ready" : "empty";
        if (albumReturn && albumReturn.focus === document.activeElement &&
            albumReturn.scroll === root.scrollTop && targets.has(route.focusKey)) restore();
    }

    const seeds = node("div");
    let previousSeed;
    function updateSeeds(snapshot, force = false) {
        const track = snapshot?.track;
        const seed = [snapshot?.source, snapshot?.target, track?.id, track?.artistId,
            track?.title, track?.artist];
        if (!force && previousSeed && seed.every((field,i) => field === previousSeed[i])) return;
        previousSeed = seed;
        targets.delete("trackRadio");
        targets.delete("artistRadio");
        seeds.replaceChildren();
        if (!current() || snapshot?.source !== "tidal" || !snapshot.target || !snapshot.track) return;
        const links = node("div", "b-seeds");
        radioLinks(links,snapshot.track,null,true);
        if (links.children.length) seeds.append(links);
    }
    function render(data) {
        content.replaceChildren();
        closeMenu = null;
        // Albums can finish before the songs. Keep their navigation targets.
        if (kind !== "radio" && !albums) targets.clear();
        message("");
        const {items,library:snapshot} = data;
        if (route.library) title.textContent = collectionTitle = data.playlist.name || "無標題";
        if (data.hidden) return message("目前未啟用個人電台。");
        if (detail && kind !== "genre") count.textContent = items.length + " 首";
        if (kind === "search") {
            searchResults(data);
        } else if (kind === "collection") {
            shelfData = data;
            const query = fold(localSearch?.text);
            const results = query && collectionMatches(data,route.shelf,query);
            const rows = results ? results.rows : items;
            const songs = route.shelf === "mysongs", albums = route.shelf === "myalbums";
            const artists = route.shelf === "myartists";
            const incomplete = snapshot?.collection_complete === false;
            shelfCounts.forEach((label,i)=>{ label.textContent = results && !incomplete ? results.counts[i] : ""; });
            count.textContent = incomplete ? "數量未確認" :
                items.length + (songs ? " 首" : albums ? " 張" : artists ? " 位" : " 份");
            if (incomplete && !rows.length) message("尚未取得完整收藏，請下次進入時核對。");
            else if (results && !rows.length) message("這個分類沒有符合的收藏。");
            else if (songs) details({...data,items:rows});
            else if (!rows.length) message(albums ? "還沒有收藏專輯。" : artists ? "還沒有收藏歌手。" : "還沒有歌單。");
            else rows.forEach(item => content.append(link(item,albums ? "album" : artists ? "artist" : "playlist")));
        } else if (kind === "radio" || kind === "genres") {
            const genres = kind === "genres";
            const tiles = node("div", genres ? "b-genres" : "b-tiles");
            const images = genres ? genreArtwork(items) : null;
            items.forEach(item => tiles.append(link(item,genres ? "genre" : "mix",images)));
            if (genres && items.length) count.textContent = items.length + " 種";
            content.append(tiles);
            if (!items.length) message(kind === "genres" ? "目前沒有曲風。" : "目前沒有個人 Mix。");
            if (kind === "radio") updateSeeds(playback.get());
        } else if (kind === "genre") {
            title.textContent = data.title || route.title || labels.genre;
            genre(data);
        } else details(data);
        if (snapshot && !snapshot.checking) {
            if (snapshot.mode === "sync" && snapshot.status !== "initial") {
                if (snapshot.status === "daily_failed" || snapshot.refreshFailed) message("無法同步");
            } else if (snapshot.reason) message(library.explain(snapshot.reason));
        }
        // The foreground check can redraw the same detail before or after
        // an edit fails. Its replacement controls must retain the notice.
        if (removal) message(removal.text,removal.busy);
        restore();
        if (albums && route.focusKey?.startsWith("album-") && !targets.has(route.focusKey))
            albumReturn = {focus:document.activeElement,scroll:root.scrollTop};
    }

    function cancel() {
        shelfData = undefined;
        for (const label of shelfCounts) label.textContent = "";
        restored = false;
        markSelection(null);
        clearTimeout(timer);
        controller?.abort();
        content.replaceChildren();
        albums?.replaceChildren();
        albumReturn = undefined;
        targets.clear();
        closeMenu = null;
        count.textContent = "";
        message("");
    }
    async function load(direction) {
        cancel();
        if (!current()) return;
        controller = new AbortController();
        const {signal} = controller;
        message(({radio:"正在載入個人 Mix…",search:"正在搜尋歌曲和歌單…",genres:"正在載入曲風…",artist:"正在載入歌曲…",
            collection:"正在載入收藏…"})[kind] || "載入中…", true);
        let data;
        try {
            const request = catalog.read(route,signal);
            if (albums) loadAlbums(signal);
            data = await request;
            if (data.library?.checking && current() && !signal.aborted) {
                render(data);
                await library.settled();
                if (!current() || signal.aborted) return;
                // A complete refresh can see the removal before its own edit receipt arrives.
                if (removal?.busy && library.removing(route.id)) {
                    const fresh = library.current();
                    if (fresh?.collection_complete === true &&
                        fresh.collection?.playlists.every(p=>p.key !== route.id)) return;
                }
                // Only this mounted shelf consumes the receipt. The catalog
                // reads the in-memory result, including any newer edits.
                data = await catalog.read(route,signal);
                if (!current() || signal.aborted) return;
                route.scrollTop = root.scrollTop;
                render(data);
                return;
            }
        } catch (error) {
            if (!current() || signal.aborted) return;
            if (library?.enabled() && (kind === "collection" || route.library)) {
                cancel();
                if (route.library) title.textContent = labels[kind];
                message(library.explain(error.message)+" 請確認設定，再重新進入收藏。");
                return;
            }
            if (kind === "genre" && error?.status === 404) {
                navigate({kind:"genres",refresh:true});
                return;
            }
            message(kind === "trackRadio" ? "這首歌的電台暫時無法使用。可返回試試歌手電台。" :
                kind === "artistRadio" ? "這位歌手的電台暫時無法使用。可返回試試其他歌曲。" :
                kind === "artist" ? "無法載入歌曲，請稍後再試。" :
                "無法載入，請稍後再試。");
            content.append(button("重試",load));
            return;
        }
        if (current() && !signal.aborted) {
            render(data);
            if (kind === "collection" && (direction === 1 || direction === -1) && content.animate &&
                !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
                content.animate([{transform:"translateX(" + direction*Math.min(16,innerWidth * .035) + "px)",opacity:.35},
                    {transform:"none",opacity:1}],{duration:165,easing:"cubic-bezier(.2,.75,.25,1)"});
            }
        }
    }

    function search() {
        const field = node("div", "b-search");
        const lens = node("span", "b-lens");
        lens.setAttribute("aria-hidden","true");
        const input = node("input");
        input.type = "search";
        input.placeholder = "搜尋歌曲或歌單";
        input.setAttribute("aria-label",input.placeholder);
        input.value = route.query || "";
        let composing = false, sent;
        function submit() {
            const query = input.value.trim();
            if (composing || sent === query || !query) return;
            sent = query;
            route.query = input.value;
            load();
        }
        function change() {
            if (composing) return;
            const query = input.value.trim();
            route.query = input.value;
            if (query === sent) return;
            cancel();
            sent = undefined;
            title.textContent = labels.search;
            route.filter = null;
            route.focusKey = null;
            route.scrollTop = 0;
            if (query) timer = setTimeout(submit,300);
            else message("");
        }
        input.addEventListener("compositionstart", () => {
            composing = true;
            sent = undefined;
            cancel();
        });
        input.addEventListener("compositionend", () => { composing = false; change(); });
        input.addEventListener("input", event => { if (!event.isComposing) change(); });
        input.addEventListener("keydown", event => {
            if (event.key === "Enter" && !event.isComposing) submit();
        });
        field.append(lens,input,button("清空搜尋", () => {
            composing = false;
            input.value = "";
            change();
            input.focus();
        }, "", ""));
        page.append(field);
        if (input.value.trim()) submit();
        else change();
    }

    page.addEventListener("keydown", event => {
        if (event.key === "Escape" && localSearch && (composing || event.isComposing)) {
            event.stopPropagation();
            return;
        }
        if (event.key === "Escape" && closeMenu) {
            event.stopPropagation();
            closeMenu();
        }
    });
    if (kind === "collection") {
        if (library?.enabled()) collectionHeader();
        collectionTabs();
    }
    if (kind === "search") search();
    else load();
    page.append(seeds,status,content);
    if (albums) page.append(albums);
    if (kind === "radio") {
        updateSeeds(playback.get());
        unsubscribe = playback.subscribe(snapshot => updateSeeds(snapshot));
    }
    return () => {
        if (restored) route.scrollTop = root.scrollTop;
        disposed = true;
        unsubscribe?.();
        cancel();
        root.replaceChildren();
    };
}
