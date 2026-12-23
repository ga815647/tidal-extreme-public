import test from "node:test";
import assert from "node:assert/strict";
import {createQueue, mountQueue} from "../src/ui_web/next/queue.js";
import {tr} from "../src/ui_web/next/language.js";

const old = {tracks:[{id:"3",title:"Old"}], queue_length:1, queue_index:0, queue_version:"old"};
const pending = {target:"host:9", queue_index:1, queue_length:3,
    tracks:[{id:"5",playable:false},{id:"3",title:"Second"},{id:"3",title:"First"}]};
const preview = {...old, pending_queue:pending};
const reply = body => ({ok:true, status:200, json:async()=>body});

function element() {
    return {children:[], dataset:{}, attributes:{}, offsetTop:60, clientHeight:90,
        addEventListener(){}, removeEventListener(){}, remove(){},
        append(...items){ this.children.push(...items); },
        replaceChildren(...items){ this.children = items; },
        setAttribute(key,value){ this.attributes[key] = value; }};
}

test("open queue switches to a read-only shuffled proposal, rolls back and commits", async t=>{
    globalThis.document = {...element(), createElement:element};
    t.after(()=>{ delete globalThis.document; });
    const root = element();
    let body = old;
    const queue = createQueue({request:async()=>reply(body)});
    const close = mountQueue(root,{queue,playback:{get:()=>({target:"host:8",queueVersion:"old",queueIndex:0})}});
    t.after(close);
    await new Promise(resolve=>setImmediate(resolve));
    const [head,status,list] = root.children[0].children;
    const titles = ()=>list.children.map(row=>row.children[2].children[0].textContent);
    assert.deepEqual(titles(),["Old"]);
    root.scrollTop = 0;
    body = preview;
    await queue.onQueueChange();
    assert.deepEqual(titles(),[tr("無標題","Untitled"),"Second","First"]);
    assert.match(head.children[2].textContent,/^3 /);
    assert.ok(list.children.every(row=>row.disabled));
    assert.equal(list.children[1].attributes["aria-current"],"true");
    assert.ok(status.textContent.includes(tr("準備中","Preparing")));
    assert.equal(root.scrollTop,30);
    body = old;
    await queue.onQueueChange();
    assert.deepEqual(titles(),["Old"]);
    assert.equal(list.children[0].disabled,false);
    assert.equal(status.textContent,"");
    body = {...preview,tracks:[],queue_length:0};
    await queue.onQueueChange();
    assert.equal(titles()[1],"Second");
    body = {...pending,queue_version:"committed"};
    await queue.onQueueChange();
    assert.equal(list.children[1].disabled,false);
    assert.equal(list.children[1].attributes["aria-current"],"true");
    assert.ok(!status.textContent.includes(tr("準備中","Preparing")));
});

test("preview cannot authorize a jump or edit and a new replace uses the committed guard",async()=>{
    const writes = [];
    const queue = createQueue({request:async(url,options)=>{
        if (url === "/tidal/queue") return reply(preview);
        writes.push([url,options.headers["X-Srova-Queue-Snapshot"]]);
        return reply({result:"ok"});
    }, foreground:()=>({source:"tidal",target:"host:8",queueVersion:"old",queueIndex:0})});
    for (const kind of ["append","jump","moveEnd","insertNext"]) {
        await assert.rejects(queue.queueAction({kind,index:0,cursor:0,version:"old",target:"host:8",
            tracks:[{id:3}]}));
    }
    await queue.queueAction({kind:"single",index:0,tracks:[{id:4}],context:{type:"track",id:"4"}});
    assert.deepEqual(writes,[["/tidal/queue/replace","0:old"]]);
});

test("invalid preview never exposes actionable rows", async()=>{
    for (const change of [{queue_index:3},{queue_length:1},{queue_index:0},{target:""}]) {
        const queue = createQueue({request:async()=>reply({...old,pending_queue:{...pending,...change}})});
        await assert.rejects(queue.read(),{code:"unconfirmed"});
    }
});

test("late proposal reads cannot overwrite the latest selection or a retired account",async()=>{
    const responses = [], views = [];
    const queue = createQueue({request:()=>new Promise(resolve=>responses.push(resolve))});
    queue.subscribe(data=>views.push(data));
    const first = queue.read(), second = queue.onQueueChange();
    responses[1](reply({...preview,pending_queue:{...pending,target:"host:10"}}));
    await second;
    responses[0](reply(preview));
    await first;
    const retired = queue.read();
    queue.dispose();
    responses[2](reply(preview));
    await retired;
    assert.equal(views.length,1);
    assert.equal(views[0].pending.target,"host:10");
});
