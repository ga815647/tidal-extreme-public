// A single account-bound membership read serves the player, menus and album pages.
export function createFavorites({root,request,account,invalidate,library}) {
    let owner="", saved=null, reading=null, serial=0;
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
        if (saved?.[type].has(id)) return true;
        if (saved?.complete || saved?.absent?.has(key)) return false;
    }
    function paint(el) {
        const {favorite:type,id}=el.dataset;
        const selected=membership(type,id);
        el.hidden=!owner || !id;
        el.disabled=!!reading || pending.has(type+id);
        if (selected===undefined) el.removeAttribute("aria-pressed");
        else el.setAttribute("aria-pressed",String(selected));
        const noun=type==="track" ? "歌曲" : type==="artist" ? "歌手" : "專輯";
        const label=selected!==undefined ? (selected ? "取消收藏" : "收藏")+noun :
            saved ? noun+"收藏未核對" : "重新確認"+noun+"收藏";
        el.setAttribute("aria-label",label);
        el.title=label;
        const text=el.querySelector("span");
        if(text) text.textContent=label;
    }
    function paintAll() { root.querySelectorAll("[data-favorite]").forEach(paint); }
    async function read() {
        if (!owner || reading) return;
        const job=reading=new AbortController();
        paintAll();
        try {
            const r=await request("/tidal/favorites/ids",{cache:"no-store",signal:job.signal});
            const data=await r.json();
            if(job!==reading || owner!==account()) return;
            if(!r.ok || r.headers.get("X-Tidal-Library-Account")!==owner ||
                !Array.isArray(data.track_ids) || !Array.isArray(data.album_ids)) throw Error();
            saved={track:new Set(data.track_ids.map(String)),album:new Set(data.album_ids.map(String)),
                artist:new Set((data.artist_ids || []).map(String)),
                complete:data.collection_complete===true || data.collection_complete==null && !library?.enabled(),
                absent:new Set((data.known_absent || []).map(({type,id})=>type+id))};
        } catch {
            if(reading===job) notice("暫時無法確認收藏，點愛心可重試");
        } finally {
            if(reading===job) { reading=null; paintAll(); }
        }
    }
    async function save(el) {
        const {favorite:type,id}=el.dataset, key=type+id;
        if(!owner || owner!==account() || !id || pending.has(key)) return;
        const selected=membership(type,id);
        if(selected===undefined) return saved ? notice("尚未核對，請先進入「我的收藏」") : read();
        const revision=serial;
        const favorite=!selected;
        pending.add(key);
        paintAll();
        try {
            if(library?.enabled()) {
                await library.edit({type,id,favorite});
                if(revision===serial) notice(favorite ? "已加入我的收藏" : "已取消收藏");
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
            notice(favorite ? "已加入我的收藏" : "已取消收藏");
        } catch {
            if(revision===serial) notice("未能確認收藏變更，請下次進入收藏時核對");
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
    function sync({account,collection}) {
        if(!owner || account!==owner) return;
        reading?.abort();
        reading=null;
        confirmed.clear();
        saved=Object.fromEntries(["track","album","artist"].map(type=>
            [type,new Set(collection[type+"s"].map(item=>String(item.id)))]));
        saved.complete=true;
        paintAll();
    }
    function observe(enabled,force=false) {
        const next=enabled ? account() : "";
        if(!force && next===owner) return;
        serial++;
        reading?.abort();
        reading=saved=null;
        pending.clear();
        confirmed.clear();
        owner=next;
        notice("");
        if(owner) read();
        else paintAll();
    }
    return {button,bind,observe,sync,acknowledge,enabled:()=>!!owner,dispose(){observe(false);result.remove();}};
}
