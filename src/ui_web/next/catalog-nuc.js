import {validArtistRows} from "./catalog.js?v=8";

// The NUC owns the TIDAL session. Consume its existing status and metadata only.
const routes = {
    search:/^\/tidal\/search\?q=[^&#?]+&limit=30$/,
    home:/^\/tidal\/home$/,
    collection:/^\/tidal\/(?:mysongs|myalbums|myartists|myplaylists)\?wait=1$/,
    artist:/^\/tidal\/artist\/[1-9]\d*(?:\/albums)?$/,
    albumTracks:/^\/tidal\/album\/[1-9]\d*$/,
    playlistTracks:/^\/tidal\/playlist\/[\w-]+$/,
    mixTracks:/^\/tidal\/mix\/[\w-]+$/,
    trackRadio:/^\/tidal\/radio\/track\/[1-9]\d*$/,
    artistRadio:/^\/tidal\/radio\/artist\/[1-9]\d*$/,
    categories:/^\/tidal\/explore\/categories(?:\?refresh=1)?$/,
    category:/^\/tidal\/explore\/category\?id=[\w-]+(?:&section=[a-f0-9]{32})?$/
};
const cancelled=()=>new DOMException("Catalog changed","AbortError");
const radioFeatures=new Set(["home","trackRadio","artistRadio","mixTracks"]);
const maxUnits=1024*1024; // bounded serialized UTF-16 length, not a JS heap size guarantee

function validRows(rows) {
    return Array.isArray(rows) && rows.every(item=>item && typeof item==="object" &&
        (!Object.hasOwn(item,"source") || item.source==="tidal"));
}

function cacheable(feature,data,path) {
    if (!data || data.error || data.ok===false || data.complete===false ||
        (data.source && data.source!=="tidal")) return false;
    if(feature==="categories") return validRows(data.categories);
    if(feature==="category") return !!data.category && validRows(data.items);
    if(feature==="search") return validRows(data.tracks) &&
        (data.playlists===undefined || validRows(data.playlists));
    if(feature==="artist") return validArtistRows(data,path.endsWith("/albums"));
    if(feature==="home") return validRows(data);
    return validRows(Array.isArray(data) ? data : data.tracks);
}

export function createNucCatalog({request, now=Date.now, onInvalid=()=>{}}) {
    const pending=new Map(), recent=new Map();
    let owner="", radio=false, units=0;
    function clear(){
        for(const job of pending.values()) job.control.abort();
        pending.clear();
        recent.clear();
        units=0;
    }
    function observe(body){
        // A legacy track-committed event includes logged_in but no identity.
        // Only an explicit logout or an account-bearing snapshot can change it.
        if(!body || (body.logged_in!==false && !Object.hasOwn(body,"tidal_library_account"))) return false;
        const next=body.logged_in===true && typeof body.tidal_library_account==="string" &&
            /^[\da-f]{32}$/.test(body.tidal_library_account) ? body.tidal_library_account : "";
        const visible=!!next && (body.show_tidal_radio ?? (next===owner ? radio : true))===true;
        if(next===owner && visible===radio) return false;
        clear();
        owner=next; radio=visible;
        return true;
    }
    function drop(key){
        const item=recent.get(key);
        if(item) units-=item.size;
        recent.delete(key);
    }
    function keep(key,entry){
        if(entry.size>maxUnits) return;
        drop(key);
        while(recent.size>=24 || units+entry.size>maxUnits) drop(recent.keys().next().value);
        recent.set(key,entry);
        units+=entry.size;
    }
    async function load(job,feature,path,key,account,timeout) {
        const {signal}=job.control;
        function check(){
            if(signal.aborted || owner!==account || pending.get(key)!==job) throw cancelled();
        }
        try {
            const response=await request(path,{method:"GET",cache:"no-store",signal},timeout);
            check();
            const marker=response.headers.get("X-Tidal-Library-Account");
            if(response.status===401 || response.status===409 || marker!=null && marker!==account){
                observe({logged_in:false});
                onInvalid();
                throw cancelled();
            }
            if(!response.ok) throw Object.assign(Error("Catalog unavailable"),{status:response.status});
            if(feature==="collection" && marker!==account) throw Error("Unverified collection");
            const text=await response.text();
            check();
            const data=JSON.parse(text);
            if(!cacheable(feature,data,path)) throw Error("Incomplete catalog");
            // Older players do not tag every route. Never cache an untagged response.
            if(marker===account){
                const ttl=feature==="search"?60000:feature==="home"?120000:300000;
                keep(key,{data,size:text.length,until:now()+ttl});
            }
            return data;
        } finally {
            if(pending.get(key)===job) pending.delete(key);
        }
    }
    async function provider(feature,url,{signal,account},timeout){
        if(!owner || account!==owner || signal?.aborted) throw cancelled();
        if(typeof url!=="string" || !Object.hasOwn(routes,feature) || !routes[feature].test(url) ||
            !radio && radioFeatures.has(feature)) throw Error("Unknown catalog request");
        let path=url;
        if(feature==="home") path+="?wait=1&view=radio";
        if(feature==="search") path+="&view=tracks_playlists";
        const refresh=feature==="categories" && url.endsWith("?refresh=1");
        const key=refresh ? "/tidal/explore/categories" : path;
        const entry=recent.get(key);
        if(entry && !refresh && now()<entry.until) {
            recent.delete(key);
            recent.set(key,entry);
            return entry.data;
        }
        if(entry) drop(key);
        let job=pending.get(key);
        if(!job) {
            job={control:new AbortController(),count:0};
            pending.set(key,job);
            job.result=load(job,feature,path,key,account,timeout);
        }
        job.count++;
        return new Promise((resolve,reject)=>{
            let done=false;
            function finish(callback,result){
                if(done) return;
                done=true;
                signal?.removeEventListener("abort",abort);
                if(--job.count===0 && pending.get(key)===job) {
                    pending.delete(key);
                    job.control.abort();
                }
                callback(result);
            }
            function abort(){finish(reject,cancelled());}
            signal?.addEventListener("abort",abort,{once:true});
            job.result.then(data=>finish(resolve,data),error=>finish(reject,error));
            if(signal?.aborted) abort();
        });
    }
    function discard(path) {
        drop(path);
        pending.get(path)?.control.abort();
        pending.delete(path);
    }
    function invalidate(shelf,deletedId) {
        discard("/tidal/"+shelf+"?wait=1");
        if(shelf!=="myplaylists") return;
        // Older hosts only return the local key, which need not be the catalog ID.
        for(const path of new Set([...recent.keys(),...pending.keys()])) {
            if(path.startsWith("/tidal/search?")) {
                // A pending combined search can still return the deleted row.
                const rows=recent.get(path)?.data.playlists;
                if(!deletedId || !rows || rows.some(row=>String(row.id)===deletedId)) discard(path);
            } else if(path.startsWith("/tidal/playlist/") &&
                (!deletedId || path==="/tidal/playlist/"+deletedId)) discard(path);
        }
    }
    return {provider,observe,invalidate,account:()=>owner,radioVisible:()=>radio,dispose:()=>observe({logged_in:false})};
}
