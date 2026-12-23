import test from "node:test";
import assert from "node:assert/strict";
import {createRoutes} from "../src/ui_web/next/boot.js";

function fixture() {
    const views=[], pending=[], entries=[];
    let cursor=0;
    const history={
        get state(){return entries[cursor];},
        replaceState(state){entries[cursor]=state;},
        pushState(state){entries.length=++cursor; entries.push(state);},
        go(n){pending.push(n);},
        back(){this.go(-1);}
    };
    const routes=createRoutes(history,()=>views.push(routes.current().kind));
    const travel=(delta=pending.shift(),notify=true)=>{
        cursor+=delta;
        if(notify) routes.pop(history.state);
    };
    return {views,pending,entries,routes,travel};
}

test("detail arrow and Escape restore the immediate origin before a delayed or missing popstate",()=>{
    const {routes,travel,views,entries}=fixture();
    routes.push({kind:"artist",id:"1"});
    routes.push({kind:"album",id:"2"});
    routes.back();
    assert.equal(routes.current().kind,"artist");
    travel(undefined,false);
    routes.back();
    assert.equal(routes.current().kind,"now");
    travel();
    assert.deepEqual(views,["artist","album","artist","now"]);
    assert.ok(entries.every(item=>Object.keys(item).sort().join()==="generation,index"));
});

test("rapid logical backs coalesce browser movement and preserve native Forward and Back",()=>{
    const {routes,travel,views}=fixture();
    routes.push({kind:"artist"});
    routes.push({kind:"album"});
    routes.back();
    routes.back();
    assert.equal(routes.current().kind,"now");
    travel();
    travel();
    assert.deepEqual(views,["artist","album","artist","now"]);
    travel(1);
    assert.equal(routes.current().kind,"artist");
    travel(-1);
    assert.equal(routes.current().kind,"now");
});

test("filtered collection and search keep their own scroll positions and stale account history cannot reopen them",()=>{
    const {routes,travel,entries}=fixture();
    const search={kind:"search",query:"abc",filter:"track",scrollTop:130};
    const shelf={kind:"collection",shelf:"myalbums",collectionSearch:{text:"z"},scrollTop:540};
    routes.push(search);
    routes.push(shelf);
    routes.push({kind:"album"});
    routes.back();
    assert.equal(routes.current(),shelf);
    travel();
    travel(-1);
    assert.equal(routes.current(),search);
    const other=fixture();
    other.routes.push({kind:"artist"});
    other.routes.pop(entries[1]);
    assert.equal(other.routes.current().kind,"now");
});

test("a new detail pushed before delayed Back survives the acknowledgement and native navigation",()=>{
    const {routes,travel,entries,views}=fixture();
    const artist={kind:"artist",id:"5"}, replacement={kind:"album",id:"9"};
    routes.push(artist);
    routes.push({kind:"album",id:"8"});
    routes.back();
    routes.push(replacement);
    assert.equal(routes.current(),replacement);
    travel();
    assert.equal(routes.current(),replacement);
    assert.deepEqual(views,["artist","album","artist","album"]);
    assert.deepEqual(entries.map(e=>e.index),[0,1,2]);
    travel(-1);
    assert.equal(routes.current(),artist);
    travel(1);
    assert.equal(routes.current(),replacement);
    travel(-1);
    travel(-1);
    assert.equal(routes.current().kind,"now");
});

test("two rapid backs then a new branch synchronize from the earliest logical parent",()=>{
    const {routes,travel,entries}=fixture();
    routes.push({kind:"artist"});
    routes.push({kind:"album"});
    routes.back();
    routes.back();
    routes.push({kind:"search"});
    routes.push({kind:"playlist"});
    travel();
    travel();
    assert.equal(routes.current().kind,"playlist");
    assert.deepEqual(entries.map(e=>e.index),[0,1,2]);
    travel(-1);
    assert.equal(routes.current().kind,"search");
    travel(-1);
    assert.equal(routes.current().kind,"now");
});

test("a delayed traversal to a truncated index keeps the new one-level branch",()=>{
    const {routes,travel,entries}=fixture();
    routes.push({kind:"search"});
    routes.push({kind:"artist"});
    routes.push({kind:"album"});
    routes.back();
    routes.back();
    routes.back();
    const replacement={kind:"collection"};
    routes.push(replacement);
    travel();
    assert.equal(routes.current(),replacement);
    travel();
    assert.equal(routes.current(),replacement);
    assert.deepEqual(entries.map(e=>e.index),[0,1]);
    travel(-1);
    assert.equal(routes.current().kind,"now");
    travel(1);
    assert.equal(routes.current(),replacement);
});
