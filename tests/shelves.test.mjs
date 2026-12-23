import test from "node:test";
import {mountBrowse} from "../src/ui_web/next/browse.js";
import assert from "node:assert/strict";
import {createLibrary} from "../src/ui_web/next/library.js";
import {createCatalog} from "../src/ui_web/next/catalog.js";
import {createFavorites} from "../src/ui_web/next/favorites.js";

const status = {ok:true,mode:"off",status:"off_confirmed",account:"a",owner:"e",revision:0,can_start:true};
function fixture() {
    const calls = [], events = [];
    const host = {enabled:true,logged:true,libraryStatus:"off_confirmed",libraryOwner:"e",account:"a",canStart:true};
    const source = {tracks:[{id:"1"}], albums:[{id:"2"}],artists:[{id:"3"}],
        playlists:[{key:"p",name:"P",count:1}],playlist:[{key:"p",name:"P",ticket:"T",tracks:[{id:"4",position:1}]}]};
    const fixture = {calls,events,host,change:body=>body};
    async function request(path,opts) {
        const payload = JSON.parse(opts.body || "{}");
        calls.push(payload);
        const {shelf} = payload;
        const data = !opts.body ? status : payload.action==="edit" ?
            {...status,revision:1,removed_key:"p",deleted_playlist_id:"p",collection_complete:false,collection:{tracks:[],albums:[],artists:[],playlists:[]}} :
            payload.action === "shelf" ? {...status,shelf,shelf_complete:true,collection_complete:false,
                collection:{[shelf==="playlist" ? "playlists" : shelf]:source[shelf]}} :
            {...status,reason:"incomplete_page",collection_complete:false,
                collection:{tracks:[],albums:[],artists:[],playlists:[]}};
        return {ok:true,json:async()=>fixture.change(data)};
    }
    const library = createLibrary({request,host:()=>host,invalidate:(...args)=>events.push(args)});
    library.observe();
    const catalog = createCatalog({account:()=>host.account,library});
    return {calls,events,host,library,catalog,
        read:(shelf,signal)=>catalog.read(shelf==="p" ? {kind:"playlist",library:true,id:"p"} :
            {kind:"collection",shelf},signal),setChange:f=>{fixture.change=f;}};
}

test("one incomplete shelf cannot hide another, and a playlist opens only on demand",async()=>{
    const f=fixture();
    f.setChange(data=>data.shelf==="tracks" ? {...data,page:2,reason:"incomplete_page",shelf_complete:false} : data);
    await f.library.enterCollection();
    assert.deepEqual(f.calls,[{}]);
    const songs=await f.read("mysongs");
    assert.equal(songs.library.shelf_complete,false);
    assert.equal(songs.items[0].playable,true);
    assert.equal((await f.read("myalbums")).items[0].id,"2");
    assert.equal((await f.read("myartists")).items[0].id,"3");
    assert.equal((await f.read("myplaylists")).items[0].id,"p");
    assert.deepEqual(f.calls.slice(1).map(x=>x.shelf),["tracks","albums","artists","playlists"]);
    const detail=await f.read("p");
    assert.equal(detail.items[0].originalIndex,0);
    assert.deepEqual(f.calls.at(-1),{action:"shelf",shelf:"playlist",key:"p",account:"a",owner:"e",revision:0});
    await f.library.edit({type:"playlist",op:"delete",key:"p",confirm:true,revision:0,ticket:"T"});
    assert.ok(f.events.some(([kind])=>kind==="edit"));
    assert.equal(f.events.at(-1)[0],"deleted");
});

test("a verified same-revision shelf survives a transient failed revisit",async()=>{
    const f=fixture();
    await f.library.enterCollection();
    assert.equal((await f.read("myalbums")).items.length,1);
    await f.library.enterCollection();
    f.setChange(data=>({...data,shelf_complete:false,collection:{albums:[]},page:1,reason:"read_failed"}));
    const data=await f.read("myalbums");
    assert.equal(data.items[0].id,"2");
    assert.equal(data.library.shelf_complete,false);
    assert.equal(data.library.page,1);
    const [,evidence]=f.events.at(-1);
    assert.equal(evidence.previous,true);
});

test("a failed first status read can be retried without navigating away",async()=>{
    const f=fixture();
    f.setChange(()=>{throw Error("offline");});
    await f.library.enterCollection();
    await assert.rejects(f.read("myalbums"));
    f.setChange(data=>data);
    assert.equal((await f.read("myartists")).items[0].id,"3");
});

test("account, revision and page cancellation retire late requests",async()=>{
    for(const why of ["owner","revision","cancel"]) {
        const f=fixture();
        await f.library.enterCollection();
        const abort=new AbortController();
        f.setChange(body=>{
            if(why==="cancel") abort.abort();
            if(why==="owner") { f.host.libraryOwner="next";f.library.observe(); }
            return why==="revision" ? {...body,revision:8} : body;
        });
        await assert.rejects(f.read("mysongs",abort.signal));
        assert.ok(!f.events.some(([,info])=>info?.shelf));
    }
});

test("search loads other categories independently, excluding playlist contents until opened",async()=>{
    const f=fixture();
    await f.library.enterCollection();
    const songs=await f.read("mysongs");
    const signal=new AbortController().signal;
    const categories=await f.library.searchShelves(songs.library,signal);
    assert.deepEqual(categories.albums,[{id:"2"}]);
    assert.equal(categories.playlists[0].tracks,undefined);
    assert.equal(f.calls.filter(call=>call.action==="shelf").length,4);
    await f.read("p");
    const fresh=await f.read("mysongs");
    assert.equal((await f.library.searchShelves(fresh.library,signal)).playlists[0].tracks[0].id,"4");
});

function browseRoot() {
    const element=tag=>({tag,dataset:{},style:{setProperty(){}},classList:{add(){}},setAttribute(k,v){this[k]=v;},
        addEventListener(name,fn){this["on"+name]=fn;}, click(){return this.onclick({currentTarget:this});},
        showModal(){this.open=true;},close(){this.open=false;},focus(){},
        children:[],append(...args){ this.children.push(...args); },replaceChildren(...args){ this.children=args; }});
    globalThis.document={createElement:element};
    return element();
}

function descendants(root) {
    return [root,...root.children.flatMap(descendants)];
}

async function sortingPage(t,shelf,source,query,storage) {
    const f=fixture(), root=browseRoot(), plays=[];
    const descriptor=Object.getOwnPropertyDescriptor(globalThis,"localStorage");
    Object.defineProperty(globalThis,"localStorage",{configurable:true,value:storage});
    t.after(()=>descriptor ? Object.defineProperty(globalThis,"localStorage",descriptor) : delete globalThis.localStorage);
    f.setChange(data=>source[data.shelf] ? {...data,collection:{[data.shelf]:source[data.shelf]}} : data);
    await f.library.enterCollection();
    const route={kind:"collection",shelf};
    if (query) route.collectionSearch={scope:f.library.scope(),text:query};
    const dispose=mountBrowse(root,{route,catalog:f.catalog,library:f.library,queueAction:action=>plays.push(action)});
    t.after(dispose);
    await new Promise(resolve=>setImmediate(resolve));
    const all=()=>descendants(root);
    const sort=()=>{
        const control=all().find(el=>/^(排序|Sort)$/.test(el["aria-label"]));
        assert.ok(control,"accessible sort button");
        control.click();
        const dialog=all().find(el=>el.tag==="dialog" && el.open);
        assert.ok(dialog,"sort opens a modal");
        const radios=descendants(dialog).filter(el=>el.type==="radio");
        return {dialog,radios,selected:radios.filter(r=>r.checked).map(r=>r.value)};
    };
    return {...f,plays,all,sort,names:()=>all().filter(el=>el.tag==="strong").map(el=>el.textContent)};
}

test("sort after search keeps row playback and Play all in visible order without refetching",async t=>{
    const tracks=[{id:"1",title:"Hit Z",album:"B",artist:"Bee",added_at:"2026-01-01T01:00:00+08:00"},
        {id:"2",title:"Other",artist:"A"},{id:"3",title:"Hit A",artist:"C",album:"A",added_at:"2026-01-01T00:00:00Z"},
        {id:"4",title:"Hit B",artist:"A",album:"A"}];
    const f=await sortingPage(t,"mysongs",{tracks},"hit");
    const calls=f.calls.length;
    assert.deepEqual(f.names(),["Hit A","Hit Z","Hit B"]);
    const {radios,selected}=f.sort();
    assert.deepEqual(radios.map(r=>r.value),["added","title","album","artist"]);
    assert.deepEqual(selected,["added"]);
    radios[2].click();
    assert.deepEqual(f.names(),["Hit A","Hit B","Hit Z"]);
    f.sort().radios[3].click();
    assert.deepEqual(f.names(),["Hit B","Hit Z","Hit A"]);
    assert.equal(f.calls.length,calls);
    assert.equal(f.plays.length,0);
    await f.all().find(el=>el.className==="b-play").click();
    await f.all().find(el=>el["aria-label"]?.endsWith(" Hit A")).click();
    assert.deepEqual(f.plays.map(p=>p.index),[0,2]);
    for (const p of f.plays)
        assert.deepEqual(p.tracks.map(row=>[row.id,row.originalIndex]),[["4",0],["1",1],["3",2]]);
    f.sort().radios[1].click();
    assert.deepEqual(f.names(),["Hit A","Hit B","Hit Z"]);
    assert.deepEqual(tracks.map(row=>row.id),["1","2","3","4"]);
    assert.deepEqual(f.plays[0].tracks.map(row=>row.id),["4","1","3"]);
});

test("each collection shelf offers its own order and remembers only the chosen key",async t=>{
    const stored=new Map();
    const storage={getItem:key=>stored.get(key),setItem:(key,value)=>stored.set(key,value)};
    const f=await sortingPage(t,"myalbums",{
        albums:[{id:"1",title:"Z",artist:"A"},{id:"2",title:"A",artist:"Z",release_date:"2020-02-02"},
            {id:"3",title:"B",release_date:"2024-01-01"}],
        artists:[{id:"1",title:"Z"},{id:"2",title:"É"}],
        playlists:[{key:"x",name:"X",last_updated:"2025-03-03"},{key:"y",name:"Y",last_updated:"2026-03-03"}]
    },null,storage);
    const switchTo=async i=>{
        f.all().find(el=>el.className==="b-filters").children[i].click();
        await new Promise(resolve=>setImmediate(resolve));
        return f.sort();
    };
    const albums=f.sort();
    assert.deepEqual(albums.radios.map(r=>r.value),["added","title","artist","release"]);
    albums.radios[2].click();
    assert.deepEqual(f.names(),["Z","A","B"]);
    f.sort().radios[3].click();
    assert.deepEqual(f.names(),["B","A","Z"]);
    assert.equal(f.all().some(el=>el.open),false);
    const artists=await switchTo(2);
    assert.deepEqual(artists.radios.map(r=>r.value),["added","title"]);
    assert.deepEqual(artists.selected,["added"]);
    artists.radios[1].click();
    assert.deepEqual(f.names(),["É","Z"]);
    const playlists=await switchTo(3);
    assert.deepEqual(playlists.radios.map(r=>r.value),["added","modified","title"]);
    playlists.radios[1].click();
    assert.deepEqual(f.names(),["Y","X"]);
    const back=await switchTo(1);
    assert.deepEqual(back.selected,["release"]);
    descendants(back.dialog).find(el=>el.className==="b-cancel").click();
    assert.equal(back.dialog.open,false);
    assert.deepEqual(f.names(),["B","A","Z"]);
    assert.deepEqual([...stored.values()],["release","title","modified"]);
});

test("storage denial leaves sorting usable and missing dates retain provider order",async t=>{
    const denied=()=>{throw Error("storage denied");};
    const f=await sortingPage(t,"myartists",{artists:[{id:"1",title:"Z"},{id:"2",title:"A",added_at:"invalid"}]},
        null,{getItem:denied,setItem:denied});
    assert.deepEqual(f.names(),["Z","A"]);
    f.sort().radios[1].click();
    assert.deepEqual(f.names(),["A","Z"]);
    assert.deepEqual(f.sort().selected,["title"]);
});

test("verified visible tracks use the ordinary count and play action with either host version",async()=>{
    for (const diagnostics of [{page:0},{reported_total:68,page:2,cause:"empty_after_retry"},{reported_total:500,page:2}]) {
        const f=fixture(), root=browseRoot();
        const tracks=Array.from({length:67},(_,i)=>({id:String(i+1)}));
        f.setChange(data=>data.shelf==="tracks" ? {...data,...diagnostics,collection:{tracks},
            reason:"stable_subset",shelf_complete:false} : data);
        await f.library.enterCollection();
        const dispose=mountBrowse(root,{route:{kind:"collection",shelf:"mysongs"},catalog:f.catalog,library:f.library});
        await new Promise(resolve=>setImmediate(resolve));
        const page=root.children[0].children, status=page.find(el=>el.className==="b-status");
        assert.match(page[0].children[1].textContent,/^67 (首|tracks)$/);
        assert.equal(status.textContent,"");
        assert.equal(status.children.length,0);
        assert.match(page.at(-1).children[0].children[0].textContent,/^(播放全部|Play all)$/);
        assert.equal(f.events.at(-1)[1].shelf_complete,false);
        dispose();
    }
});

for (const [reason,total] of [["incomplete_page",2],["invalid_item",100],["revision_changed",3]]) {
    test(`a gap of 1/${total} with ${reason} warns and offers only loaded tracks`,async()=>{
        const f=fixture(), root=browseRoot();
        f.setChange(data=>data.shelf==="tracks" ? {...data,reported_total:total,page:2,
            reason,shelf_complete:false} : data);
        await f.library.enterCollection();
        const dispose=mountBrowse(root,{route:{kind:"collection",shelf:"mysongs"},catalog:f.catalog,library:f.library});
        await new Promise(resolve=>setImmediate(resolve));
        const page=root.children[0].children, status=page.find(el=>el.className==="b-status");
        assert.match(page[0].children[1].textContent,/數量未確認|Count unknown/);
        assert.doesNotMatch(status.textContent,/TIDAL/);
        assert.ok(status.children.some(el=>/重試|Retry/.test(el.textContent)));
        assert.match(page.at(-1).children[0].children[0].textContent,/播放已載入的歌曲|Play loaded tracks/);
        dispose();
    });
}

test("the active shelf names the failed page, with a retry instead of an empty state",async()=>{
    const f=fixture(), root=browseRoot();
    f.setChange(data=>data.shelf==="albums" ? {...data,collection:{albums:[]},page:2,
        reason:"incomplete_page",shelf_complete:false} : data);
    await f.library.enterCollection();
    const dispose=mountBrowse(root,{route:{kind:"collection",shelf:"myalbums"},
        catalog:f.catalog,library:f.library});
    await new Promise(resolve=>setImmediate(resolve));
    const status=root.children[0].children.find(el=>el.className==="b-status");
    assert.match(status.textContent,/專輯|Albums/);
    assert.match(status.textContent,/2/);
    assert.ok(status.children.some(el=>/重試|Retry/.test(el.textContent)));
    dispose();
    const leave=mountBrowse(root,{route:{kind:"collection",shelf:"myalbums",
        collectionSearch:{scope:f.library.scope(),text:"p"}},catalog:f.catalog,library:f.library});
    await new Promise(resolve=>setImmediate(resolve));
    const content=root.children[0].children.at(-1);
    assert.ok(content.children.some(el=>/已開啟|opened/.test(el.textContent)));
    leave();
});

test("membership evidence is scoped to the shelf actually checked",async()=>{
    globalThis.document={createElement:()=>({dataset:{},setAttribute(k,v){this[k]=v;},
        removeAttribute(k){delete this[k];},querySelector(){},append(){}})};
    const f=createFavorites({root:{append(){},querySelectorAll(){return [];}},
        request:async()=>({ok:true,headers:{get:()=>"a"},json:async()=>({track_ids:[],album_ids:[],collection_complete:false})}),
        account:()=>"a",library:{enabled:()=>true}});
    f.observe(true);
    await new Promise(resolve=>setImmediate(resolve));
    f.sync({account:"a",shelf:"tracks",shelf_complete:true,collection:{tracks:[{id:"1"}]}});
    const pressed=(type,id)=>f.button(type,id)["aria-pressed"];
    assert.equal(pressed("track","1"),"true");
    assert.equal(pressed("track","2"),"false");
    assert.equal(pressed("album","1"),"false");
    f.sync({account:"a",shelf:"albums",shelf_complete:false,collection:{albums:[{id:"5"}]}});
    assert.equal(pressed("album","5"),"true");
    assert.equal(pressed("album","2"),"false");
    assert.equal(pressed("track","1"),"true");
    f.acknowledge({type:"track",id:"9",favorite:true});
    f.sync({account:"a",shelf:"tracks",shelf_complete:false,collection:{tracks:[{id:"2"}]}});
    assert.equal(pressed("track","1"),"true");
    assert.equal(pressed("track","2"),"true");
    assert.equal(pressed("track","3"),"false");
    assert.equal(pressed("track","9"),"true");
    assert.equal(pressed("album","5"),"true");
    f.sync({account:"a",collection:{tracks:[{id:"1"}],albums:[{id:"5"}],artists:[]}});
    f.sync({account:"a",shelf:"tracks",shelf_complete:false,collection:{tracks:[{id:"2"}]}});
    assert.equal(pressed("track","1"),"true");
    assert.equal(pressed("track","3"),"false");
    assert.equal(pressed("album","5"),"true");
    assert.equal(pressed("album","6"),"false");
});

const tick = () => new Promise(resolve=>setImmediate(resolve));

test("open and each foreground read three categories once, outside decoding, never on song changes", async()=>{
    const f=fixture();
    await f.library.foreground({pending:{stage:"decoding"}});
    assert.deepEqual(f.calls,[]);
    await f.library.foreground({trackId:"11"});
    const reads=()=>f.calls.filter(x=>x.shelf).map(x=>x.shelf);
    assert.deepEqual(reads(),["tracks","albums","artists"]);
    await f.library.foreground({trackId:"12"});
    await f.library.enterCollection();
    await f.read("mysongs");
    await f.read("myalbums");
    await f.read("myartists");
    assert.equal(reads().length,3);
    f.library.background();
    await f.library.foreground({trackId:"12"});
    assert.equal(reads().length,6);
    f.host.logged=false;
    f.library.observe();
    await f.library.foreground({});
    assert.equal(reads().length,6);
});

test("shelf and foreground share pending reads, later revisions and switched owners discard them",async()=>{
    for(const why of ["overlap","edit","switch"]) {
        const f=fixture();
        await f.library.enterCollection();
        const wait=Promise.withResolvers();
        f.setChange(data=>data.shelf==="tracks" ? wait.promise.then(()=>data) : data);
        const read=f.read("mysongs").catch(()=>null);
        await tick();
        const refresh=f.library.foreground({});
        await tick();
        if(why==="edit") await f.library.edit({type:"track",id:"1",favorite:false});
        if(why==="switch") { f.host.libraryOwner="e2";f.library.observe(); }
        wait.resolve();
        await refresh;
        const result=await read;
        assert.equal(f.calls.filter(x=>x.shelf==="tracks").length,1);
        assert.equal(!!result,why==="overlap");
        assert.equal(f.events.some(([,b])=>b?.shelf==="tracks"),why==="overlap");
    }
});

test("private ready foreground only reads favorite shelves", async()=>{
    const f=fixture();
    f.host.libraryStatus="ready";
    f.library.observe();
    f.setChange(body=>({...body,mode:"sync",status:"ready"}));
    await f.library.foreground({});
    assert.deepEqual(f.calls.map(x=>x.action),[undefined,"shelf","shelf","shelf"]);
    assert.equal(f.events.filter(([,body])=>body?.shelf).length,3);
});

test("a hollow heart adds even during the RAM read, a solid one removes, failed writes preserve state",async()=>{
    const buttons=[],changes=[],ram=Promise.withResolvers();
    globalThis.document={createElement:()=>({dataset:{},setAttribute(k,v){this[k]=v;},
        removeAttribute(k){delete this[k];},querySelector(){},append(){},remove(){}})};
    let fail=false;
    const f=createFavorites({root:{append(){},querySelectorAll(){return buttons;}},
        account:()=>"a",library:{enabled:()=>true,edit:async change=>{
            changes.push(change);
            if(fail) throw Error();
            f.acknowledge(change);
        }},request:()=>ram.promise});
    f.observe(true);
    for(const type of ["track","album","artist"]) {
        const el=f.button(type,"1");
        buttons.push(el);
        const click=async()=>{el.onclick({stopPropagation(){}});await tick();};
        assert.equal(el["aria-pressed"],"false");
        assert.equal(el.disabled,false);
        await click();
        assert.deepEqual(changes.at(-1),{type,id:"1",favorite:true});
        assert.equal(el["aria-pressed"],"true");
        fail=true;
        await click();
        assert.equal(el["aria-pressed"],"true");
        fail=false;
        await click();
        assert.deepEqual(changes.at(-1),{type,id:"1",favorite:false});
        assert.equal(el["aria-pressed"],"false");
    }
    ram.resolve({ok:true,headers:{get:()=>"a"},json:async()=>({track_ids:["1"],album_ids:["1"],artist_ids:["1"]})});
    await tick();
    assert.ok(buttons.every(el=>el["aria-pressed"]==="false"));
    f.observe(false);
    assert.ok(buttons.every(el=>el.hidden));
    f.dispose();
});

test("overlapping foreground status failures settle and wait for the next foreground",async()=>{
    const f=fixture(), wait=Promise.withResolvers();
    await f.library.foreground({});
    f.library.background();
    f.setChange(()=>wait.promise);
    const one=f.library.foreground({}), two=f.library.foreground({});
    wait.reject(Error("offline"));
    await Promise.all([one,two]);
    await f.library.foreground({});
    assert.equal(f.calls.length,5);
    assert.equal(f.library.current().account,"a");
});

test("a foreground receipt updates mounted search rows in place and retains scroll",async()=>{
    const f=fixture(),root=browseRoot();
    const route={kind:"collection",shelf:"myalbums",collectionSearch:{scope:f.library.scope(),text:"match"}};
    let title="Match before";
    f.setChange(data=>data.shelf==="albums" ? {...data,collection:{albums:[{id:"9",title}]}} : data);
    await f.library.foreground({});
    await f.library.enterCollection();
    const dispose=mountBrowse(root,{route,catalog:f.catalog,library:f.library});
    await tick();
    root.scrollTop=91;
    const names=()=>descendants(root).filter(x=>x.tag==="strong").map(x=>x.textContent);
    assert.deepEqual(names(),["Match before"]);
    title="Match after";
    f.library.background();
    await f.library.foreground({});
    await tick();
    assert.deepEqual(names(),["Match after"]);
    assert.equal(root.scrollTop,91);
    assert.equal(route.collectionSearch.text,"match");
    assert.equal(f.calls.filter(x=>x.shelf==="playlists").length,1);
    dispose();
});

test("a shelf finishing during foreground status inspection is only read once",async()=>{
    const f=fixture(), status=Promise.withResolvers(), tracks=Promise.withResolvers();
    await f.library.enterCollection();
    f.setChange(data=>(data.shelf ? tracks : status).promise.then(()=>data));
    const read=f.read("mysongs");
    await tick();
    const refresh=f.library.foreground({});
    tracks.resolve();
    await read;
    status.resolve();
    await refresh;
    await f.read("mysongs");
    assert.equal(f.calls.filter(x=>x.shelf==="tracks").length,1);
});

test("a confirmed removal patches a refreshed shelf without asking a lagging provider to undo it",async()=>{
    const f=fixture();
    await f.library.foreground({});
    await f.library.enterCollection();
    assert.equal((await f.read("mysongs")).items.length,1);
    await f.library.edit({type:"track",id:"1",favorite:false});
    f.setChange(data=>({...data,revision:1}));
    assert.equal((await f.read("mysongs")).items.length,0);
    assert.equal((await f.read("myalbums")).items.length,1);
    assert.equal(f.calls.filter(x=>x.shelf).length,3);
});

test("late playlist search fills its count without undoing newer same-revision favorites",async()=>{
    const f=fixture(),root=browseRoot(),wait=Promise.withResolvers();
    const route={kind:"collection",shelf:"myalbums",collectionSearch:{scope:f.library.scope(),text:"match"}};
    let current=false;
    f.setChange(data=>{
        if (data.shelf==="playlists") return wait.promise.then(()=>({...data,
            collection:{playlists:[{key:"p",name:"Match playlist",count:1}]}}));
        if (data.shelf==="tracks") return {...data,collection:{tracks:current ? [] : [{id:"1",title:"Match track"}]}};
        if (data.shelf==="albums") return {...data,collection:{albums:[current ?
            {id:"8",title:"Match after"} : {id:"9",title:"Match before"}]}};
        return data;
    });
    await f.library.foreground({});
    await f.library.enterCollection();
    const dispose=mountBrowse(root,{route,catalog:f.catalog,library:f.library});
    await tick();
    const names=()=>descendants(root).filter(x=>x.tag==="strong").map(x=>x.textContent);
    const count=shelf=>descendants(root).find(x=>x.id==="matches-"+shelf).textContent;
    assert.deepEqual(names(),["Match before"]);
    current=true;
    root.scrollTop=89;
    f.library.background();
    await f.library.foreground({});
    await tick();
    assert.deepEqual(names(),["Match after"]);
    wait.resolve();
    await tick();
    assert.deepEqual(names(),["Match after"]);
    assert.equal(count("myplaylists"),1);
    assert.equal(count("mysongs"),0);
    assert.equal(root.scrollTop,89);
    dispose();
});

test("overlapping foreground reads sharing delayed tracks cannot revive removed album matches",async()=>{
    const f=fixture(),root=browseRoot(),wait=Promise.withResolvers();
    const route={kind:"collection",shelf:"myalbums",collectionSearch:{scope:f.library.scope(),text:"match"}};
    let albums=[{id:"8",title:"Match A"},{id:"9",title:"Match B"}], delay=false;
    f.setChange(data=>{
        if (data.shelf==="tracks" && delay) return wait.promise.then(()=>({...data,
            collection:{tracks:[{id:"5",title:"Match shared"}]}}));
        if (data.shelf==="albums") return {...data,collection:{albums}};
        return data;
    });
    await f.library.foreground({});
    await f.library.enterCollection();
    const dispose=mountBrowse(root,{route,catalog:f.catalog,library:f.library});
    await tick();
    const count=shelf=>descendants(root).find(x=>x.id==="matches-"+shelf).textContent;
    assert.equal(count("myalbums"),2);
    delay=true;
    f.library.background();
    const first=f.library.foreground({});
    await tick();
    albums=[];
    f.library.background();
    const second=f.library.foreground({});
    await tick();
    assert.equal(f.calls.filter(x=>x.shelf==="tracks").length,2);
    assert.equal(f.calls.filter(x=>x.shelf==="albums").length,3);
    wait.resolve();
    await Promise.all([first,second]);
    await tick();
    assert.equal(count("myalbums"),0);
    assert.equal(count("mysongs"),1);
    assert.equal(descendants(root).filter(x=>x.tag==="strong").length,0);
    dispose();
});
