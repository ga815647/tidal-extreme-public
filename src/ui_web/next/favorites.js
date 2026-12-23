import {tr} from "./language.js?v=1";
// A single account-bound membership read serves the player, menus and album pages.
export function createFavorites({root,request,account,invalidate,library}) {
    const types=["track","album","artist"];
    const saved={};
    let owner="", reading=null, serial=0;
    const pending=new Set(), confirmed=new Map();
    const result=document.createElement("div");
    result.className="favorite-result";
    result.setAttribute("role","status");
    root.append(result);
    let timer;
    function notice(text) {
        clearTimeout(timer);
        result.textContent=text;
        if (text) timer=setTimeout(()=>notice(""),3000);
    }
    function membership(type,id) {
        const key=type+id;
        if (confirmed.has(key)) return confirmed.get(key);
        return saved[type]?.has(id) ?? false;
    }
    function paint(el) {
        const {favorite:type,id}=el.dataset;
        const selected=membership(type,id);
        el.hidden=!owner || !id;
        el.disabled=pending.has(type+id);
        el.setAttribute("aria-pressed",String(selected));
        const noun=type==="track" ? tr("歌曲", "track") : type==="artist" ? tr("歌手", "artist") : tr("專輯", "album");
        const label=selected ? tr("取消收藏"+noun, "Remove "+noun+" from favorites") :
            tr("收藏"+noun, "Add "+noun+" to favorites");
        el.setAttribute("aria-label",label);
        el.title=label;
        const text=el.querySelector("span");
        if(text) text.textContent=label;
    }
    function paintAll() { root.querySelectorAll("[data-favorite]").forEach(paint); }
    async function read() {
        if (!owner || reading) return;
        const job=reading=new AbortController();
        job.refreshed=new Set();
        paintAll();
        try {
            const r=await request("/tidal/favorites/ids",{cache:"no-store",signal:job.signal});
            const data=await r.json();
            if(job!==reading || owner!==account()) return;
            if(!r.ok || r.headers.get("X-Tidal-Library-Account")!==owner ||
                !Array.isArray(data.track_ids) || !Array.isArray(data.album_ids)) throw Error();
            for(const type of types) {
                // A shelf can finish before this RAM snapshot.
                const ids=data[type+"_ids"];
                if(!job.refreshed.has(type) && Array.isArray(ids))
                    saved[type]=new Set([...ids.map(String),...(saved[type] || [])]);
            }
        } catch {
            // A foreground provider read can still populate each shelf.
        } finally {
            if(reading===job) { reading=null; paintAll(); }
        }
    }
    async function save(el) {
        const {favorite:type,id}=el.dataset, key=type+id;
        if(!owner || owner!==account() || !id || pending.has(key)) return;
        const selected=membership(type,id);
        const revision=serial;
        const favorite=!selected;
        pending.add(key);
        paintAll();
        try {
            if(library?.enabled()) {
                await library.edit({type,id,favorite});
                if(revision===serial) notice(favorite ? tr("已加入我的收藏", "Added to favorites") : tr("已取消收藏", "Removed from favorites"));
                return;
            }
            const r=await request("/api/settings/tidal-favorite",{method:"POST",
                headers:{"Content-Type":"application/json"},
                body:JSON.stringify({account:owner,type,id,favorite})},15000);
            const data=await r.json();
            if(revision!==serial || owner!==account()) return;
            if(!r.ok || data?.ok!==true || data.account!==owner || data.type!==type ||
                data.id!==id || data.favorite!==favorite) throw Error();
            acknowledge({type,id,favorite});
            invalidate(type);
            notice(favorite ? tr("已加入我的收藏", "Added to favorites") : tr("已取消收藏", "Removed from favorites"));
        } catch {
            if(revision===serial) notice(tr("未能確認收藏變更", "Could not confirm the change to favorites."));
        } finally {
            if(revision===serial) { pending.delete(key); paintAll(); }
        }
    }
    function bind(el,id) {
        el.dataset.id=/^[1-9]\d{0,18}$/.test(String(id)) ? String(id) : "";
        paint(el);
    }
    function button(type,id,iconOnly=false) {
        const el=document.createElement("button");
        el.type="button";
        el.dataset.favorite=type;
        el.innerHTML='<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 20.5 3.7 12a5.5 5.5 0 0 1 7.8-7.8l.5.5.5-.5a5.5 5.5 0 0 1 7.8 7.8Z"/></svg>';
        if(!iconOnly) el.append(document.createElement("span"));
        el.onclick=event=>{event.stopPropagation();save(el);};
        bind(el,id);
        return el;
    }
    function acknowledge(change) {
        if (!owner || owner!==account()) return;
        confirmed.set(change.type+change.id,change.favorite);
        paintAll();
    }
    function sync({account,collection,shelf,shelf_complete}) {
        if(!owner || account!==owner) return;
        if(shelf && !["tracks","albums","artists"].includes(shelf)) return;
        for(const type of types) {
            if(shelf && shelf!==type+"s") continue;
            const rows=collection[type+"s"];
            if(shelf && !shelf_complete) {
                saved[type] ??= new Set();
                for(const row of rows) saved[type].add(String(row.id));
                continue;
            }
            reading?.refreshed.add(type);
            saved[type]=new Set(rows.map(row=>String(row.id)));
            for(const key of confirmed.keys()) if(key.startsWith(type)) confirmed.delete(key);
        }
        paintAll();
    }
    function observe(enabled,force=false) {
        const next=enabled ? account() : "";
        if(!force && next===owner) return;
        serial++;
        reading?.abort();
        reading=null;
        for(const type of types) delete saved[type];
        pending.clear();
        confirmed.clear();
        owner=next;
        notice("");
        if(owner) read();
        else paintAll();
    }
    return {button,bind,observe,sync,acknowledge,enabled:()=>!!owner,dispose(){observe(false);result.remove();}};
}
