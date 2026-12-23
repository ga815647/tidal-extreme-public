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
    assert.deepEqual(evidence.collection.albums,[]);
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
    const element=()=>({dataset:{},style:{setProperty(){}},classList:{add(){}},setAttribute(){},addEventListener(){},
        children:[],append(...args){ this.children.push(...args); },replaceChildren(...args){ this.children=args; }});
    globalThis.document={createElement:element};
    return element();
}

test("verified visible tracks use the ordinary count and play action with either host version",async()=>{
    for (const diagnostics of [{page:0},{reported_total:68,page:2,cause:"empty_after_retry"}]) {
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

for (const [reason,total] of [["incomplete_page",2],["stable_subset",100],["stable_subset",3]]) {
    test(`a gap of 1/${total} with ${reason} warns and offers only loaded tracks`,async()=>{
        const f=fixture(), root=browseRoot();
        f.setChange(data=>data.shelf==="tracks" ? {...data,reported_total:total,page:2,
            reason,shelf_complete:false} : data);
        await f.library.enterCollection();
        const dispose=mountBrowse(root,{route:{kind:"collection",shelf:"mysongs"},catalog:f.catalog,library:f.library});
        await new Promise(resolve=>setImmediate(resolve));
        const page=root.children[0].children, status=page.find(el=>el.className==="b-status");
        assert.match(page[0].children[1].textContent,/數量未確認|Count unknown/);
        assert.match(status.textContent,new RegExp("TIDAL.*"+total));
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
    assert.equal(pressed("album","1"),undefined);
    f.sync({account:"a",shelf:"albums",shelf_complete:false,collection:{albums:[{id:"5"}]}});
    assert.equal(pressed("album","5"),"true");
    assert.equal(pressed("album","2"),undefined);
    assert.equal(pressed("track","1"),"true");
    f.acknowledge({type:"track",id:"9",favorite:true});
    f.sync({account:"a",shelf:"tracks",shelf_complete:false,collection:{tracks:[{id:"2"}]}});
    assert.equal(pressed("track","1"),undefined);
    assert.equal(pressed("track","2"),"true");
    assert.equal(pressed("track","3"),undefined);
    assert.equal(pressed("track","9"),"true");
    assert.equal(pressed("album","5"),"true");
    f.sync({account:"a",collection:{tracks:[{id:"1"}],albums:[{id:"5"}],artists:[]}});
    f.sync({account:"a",shelf:"tracks",shelf_complete:false,collection:{tracks:[{id:"2"}]}});
    assert.equal(pressed("track","1"),undefined);
    assert.equal(pressed("track","3"),undefined);
    assert.equal(pressed("album","5"),"true");
    assert.equal(pressed("album","6"),"false");
});
