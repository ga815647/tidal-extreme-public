import {tr} from "./language.js?v=1";
import {request} from "./request.js?v=1";
import {createFavorites} from "./favorites.js?v=8";
import {createLibrary} from "./library.js?v=18";
import {createPlayback} from "./playback.js?v=9";
import {mountPlayer} from "./player.js?v=15";
import {mountSettings} from "./settings.js?v=21";
import {createCatalog} from "./catalog.js?v=9";
import {createNucCatalog} from "./catalog-nuc.js?v=10";
import {mountBrowse} from "./browse.js?v=35";
import {createQueue,mountQueue} from "./queue.js?v=15";

const shell = `
<header class="bar">
  <div class="wordmark"><svg width="32" height="24" viewBox="0 0 36 26" aria-hidden="true">
    <path fill="currentColor" d="M7 2H36L31 7H4ZM4 10H30L25 15H1ZM2 18H24L19 23H0Z"/></svg>EXTREME</div>
  <button type="button" class="library-required" hidden>${tr("核對收藏以播放", "Check library to play")}</button>
  <div class="settings"></div>
</header>
<div class="library-warning" role="status" hidden></div>
<nav aria-label="${tr("探索音樂", "Explore music")}">
  <button data-nav="radio"><svg viewBox="0 0 24 24" aria-hidden="true">
    <circle cx="12" cy="12" r="2"/><path d="M8 7a7 7 0 0 0 0 10M16 7a7 7 0 0 1 0 10M5 4a11 11 0 0 0 0 16M19 4a11 11 0 0 1 0 16"/></svg>Radio</button>
  <button data-nav="search"><svg viewBox="0 0 24 24" aria-hidden="true">
    <circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>${tr("搜尋", "Search")}</button>
  <button data-nav="genre"><svg viewBox="0 0 24 24" aria-hidden="true">
    <path d="M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z"/></svg>${tr("曲風", "Genres")}</button>
  <button data-nav="collection" aria-label="${tr("我的收藏", "My collection")}"><svg viewBox="0 0 24 24" aria-hidden="true">
    <path d="M12 20.5 3.7 12a5.5 5.5 0 0 1 7.8-7.8l.5.5.5-.5a5.5 5.5 0 0 1 7.8 7.8Z"/></svg>${tr("收藏", "Collection")}</button>
</nav>
<main tabindex="-1" hidden></main>
<div class="player"></div>`;

const value = getter => typeof getter === "function" ? getter() : getter;
const view = kind => kind === "genres" ? "genre" : kind;
const queueTarget = snapshot => snapshot.source === "tidal" && !snapshot.live ? snapshot.target : null;

// Routes live in memory. History carries only the session generation and
// index, never the account, query, title, or track identity.
export function createRoutes(history,render) {
    const generation = crypto.getRandomValues(new Uint32Array(4)).join("-");
    const stack = [{kind:"now"}];
    let index = 0, pending;
    const current = () => stack[index];
    history.replaceState({generation,index},"");

    function align(base) {
        // Render immediately, but do not write a new branch over an in-flight
        // traversal. Keep its earliest logical parent until the cursor arrives.
        const state = history.state;
        if (pending) {
            base = Math.min(base,pending.base);
            if (state?.generation === generation && state.index === pending.from) {
                pending.base = base;
                return;
            }
            // Some embedded browsers move the cursor without sending popstate.
            pending = undefined;
        }
        if (state?.generation !== generation) history.replaceState({generation,index:base},"");
        else if (state.index > base) {
            pending = {from:state.index,to:base,base};
            if (state.index === base+1) history.back();
            else history.go(base-state.index);
            return;
        }
        for (let i=base+1; i<=index; i++) history.pushState({generation,index:i},"");
    }
    function push(route) {
        const previous = current();
        if (!route.refresh) {
            index++;
            stack.length = index;
            align(index-1);
        }
        stack[index] = route;
        render(route.refresh ? null : previous);
    }
    function back(target = index-1) {
        if (target < 0 || target >= index) return;
        const previous = current();
        index = target;
        render(previous,true);
        align(index);
    }
    function pop(state) {
        const traversal = pending;
        pending = undefined;
        // A new branch may have truncated the acknowledged index already.
        const ours = state?.generation === generation;
        if (ours && traversal && traversal.to === state.index) return align(traversal.base);
        const same = ours && stack[state.index];
        const next = same ? state.index : 0;
        if (next === index) return;
        const previous = current(), reverse = next < index;
        index = next;
        render(same && previous,reverse);
    }
    return {stack,current,push,back,pop,get index(){return index;}};
}

export function boot(root, dependencies = {}) {
    root.innerHTML = shell;
    const find = selector => root.querySelector(selector);
    const player = find(".player"), main = find("main");
    const life = new AbortController();
    const {signal} = life;
    const listen = (el,type,handler) => el.addEventListener(type,handler,{signal});
    const send = (url,options = {},timeout) => (dependencies.request || request)(url,{
        ...options, signal:options.signal ? AbortSignal.any([signal,options.signal]) : signal
    },timeout);
    const nuc = !dependencies.provider && !Object.hasOwn(dependencies,"account") &&
        createNucCatalog({request:send,onInvalid:() => {changed(); playback.refresh();}});
    const source = nuc || dependencies;
    let host = {};
    const gate = find(".library-required");
    const warning = find(".library-warning");
    function showWarning(message = "") {
        host.warning = message;
        if (warning.textContent === message) return;
        for (const output of root.querySelectorAll(".library-warning")) {
            output.textContent = message;
            output.hidden = !message;
        }
    }
    function admission() {
        gate.hidden = !host.logged || library.canPlay();
        player.inert = !gate.hidden;
    }
    function retirePlaylist(id,local) {
        // Include Forward entries, leaving unrelated navigation in place.
        const {stack} = routes;
        const active = routes.current();
        stack.forEach((route,i)=>{
            if (route.kind === "playlist" && !!route.library === local && route.id === id)
                stack[i] = {...stack[i-1]};
        });
        return active !== routes.current();
    }
    const library = nuc ? createLibrary({request:send,host:()=>host,
        invalidate(kind,info,change) {
            if (kind === "deleted") {
                const id = info.deleted_playlist_id;
                nuc.invalidate("myplaylists",id);
                if (id && retirePlaylist(id,false)) return routes.back();
                // The user may have navigated away before the receipt.
                const route = routes.current();
                if ((route.kind === "search" && route.query) ||
                    (!id && route.kind === "playlist" && !route.library)) render();
                return;
            }
            if (kind === "logout") {
                // Retire this account immediately, even if the next status read fails.
                host = {};
                nuc.observe({logged_in:false});
                favorites.observe(false);
                admission();
                changed();
                return;
            }
            admission();
            if (info?.warning != null) showWarning(info.warning);
            if (change && change.type !== "playlist") favorites.acknowledge(change);
            // A private RAM snapshot (including a failed sync) can predate
            // newer provider membership. Only a checked sync replaces it.
            else if (info?.collection && (info.shelf || info.checked)) favorites.sync(info);
            if (kind === "mode" && !info?.pending_mode) favorites.observe(host.logged && library.canPlay(),true);
            if (kind === "edit" && change?.type === "playlist" && ["delete","unfollow"].includes(change.op)) {
                if (retirePlaylist(change.key,true)) return routes.back();
                if (!info) return;
            }
            // Keep the pending detail mounted until its own receipt arrives.
            const route = routes.current();
            if (kind === "edit" && route?.library && library.removing(route.id) &&
                info?.collection_complete && !info.collection.playlists.some(p=>p.key === route.id)) return;
            if ((kind === "edit" || kind === "mode") &&
                (routes.current()?.kind === "collection" || routes.current()?.library)) render();
        }}) : null;
    const favorites = nuc ? createFavorites({root,request:send,account:nuc.account,library,
        invalidate(type) {
            nuc.invalidate(type === "track" ? "mysongs" : "myalbums");
            if (routes.current()?.kind === "collection") render();
        }}) : null;
    const playback = createPlayback({request:send,openStream:dependencies.openStream,
        onCatalogStatus:body => {
            if (!nuc) return;
            const reset = nuc.observe(body);
            if (body.session_settings != null || body.logged_in === false) {
                host = {enabled:body.session_settings === 1, logged:body.logged_in === true,
                    accountSync:body.account_sync, epoch:playback.get().version?.epoch,
                    sessionHost:body.session_host === true,
                    libraryStatus:body.library_status, libraryOwner:body.library_owner, canStart:body.library_can_start,
                    logoutFailed:body.logout_failed === true,
                    account:body.tidal_library_account, expiry:body.tidal_expiry_band};
                showWarning(body.library_warning);
                library.observe();
                admission();
                favorites.observe(host.enabled && host.logged && library.canPlay());
            }
            if (reset) changed();
        },
        onQueueChange:version => queue.onQueueChange(version)});
    const newQueue = () => createQueue({request:send,onChange:playback.refresh,online:dependencies.online,
        foreground:() => !signal.aborted && account && account !== "logged-out" && account === value(source.account) &&
            (!library || library.canPlay()) ? playback.get() : null});
    let queue = newQueue();
    let catalog, account, radio, routes, unmount, returnFocus;

    function reset() {
        account = value(source.account);
        radio = value(source.radioVisible);
        catalog = createCatalog({provider:source.provider,account:() => value(source.account),
            radioVisible:() => value(source.radioVisible),library});
        routes = createRoutes(history,render);
        returnFocus = null;
        render();
    }
    function changed() {
        if (account === value(source.account) && radio === value(source.radioVisible)) return false;
        queue.dispose();
        queue = newQueue();
        reset();
        return true;
    }
    function navigate(route) {
        if (signal.aborted || changed()) return;
        if (route.kind === "back") return routes.back();
        const previous = routes.current();
        if (route.kind === previous.kind && !route.id && !route.refresh && !route.collectionSearch) return;
        if (route.kind === "collection" && previous.collectionShelf) {
            // The Collection tab returns to the same filtered shelf as Back.
            const {stack,index} = routes;
            let parent = index - 1;
            while (stack[parent]?.collectionShelf) parent--;
            if (stack[parent]?.collectionSearch) return routes.back(parent);
            route.shelf = previous.collectionShelf;
        }
        if (!route.refresh && previous.kind === "now") returnFocus = document.activeElement;
        routes.push(route);
    }
    // Navigation is synchronous. Animate only the arriving surface, never an
    // outgoing copy of account data or an overlay that could intercept taps.
    const tabs = ["radio","search","genres","collection"];
    let motion = [];
    function move(previous,kind,reverse) {
        motion.forEach(animation => animation.cancel());
        motion = [];
        if (!previous || previous === "collection" && kind === previous || !player.animate || document.hidden ||
            window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
        const enter = (el,offset,duration) => {
            const animation = el.animate([{transform:offset,opacity:.3},{transform:"none",opacity:1}],
                {duration,easing:"cubic-bezier(.2,.75,.25,1)"});
            motion.push(animation);
        };
        if (kind === "now" || previous === "now") {
            if (kind === previous) return;
            // Keep the transport, Radio actions and tab hit areas stationary.
            if (kind === "now") {
                enter(find(".np-cover"),"translateY(48px)",255);
                enter(find(".np-line"),"translateY(15px)",220);
                enter(find(".np-lyrics"),"translateY(35px)",235);
            } else {
                enter(find(".np-summary"),"translateY(-22px)",220);
                enter(main,"none",175);
            }
            return;
        }
        const from = tabs.indexOf(previous), to = tabs.indexOf(kind);
        const back = from >= 0 && to >= 0 ? to < from : reverse;
        const step = Math.min(16,innerWidth * .025);
        enter(main,"translateX(" + (back ? -step : step) + "px)",185);
    }
    function render(from, reverse = false) {
        const previous = from?.kind;
        unmount?.();
        unmount = null;
        main.replaceChildren();
        const route = routes.current(), now = route.kind === "now";
        if (route.collectionSearch?.scope.aborted) delete route.collectionSearch;
        if (route.kind === "collection" && previous && previous !== "collection" &&
            !from.collectionShelf && library?.enabled()) library.enterCollection();
        root.classList.toggle("browsing",!now);
        main.hidden = now;
        player.toggleAttribute("data-mini",!now);
        move(previous,route.kind,reverse);
        const close = find(".ns-close");
        if (now) close.dataset.control = "now";
        else delete close.dataset.control;
        for (const tab of root.querySelectorAll("nav button")) {
            tab.setAttribute("aria-pressed",String(tab.dataset.nav === view(route.kind)));
        }
        if (now) {
            delete main.dataset.view;
            returnFocus?.focus({preventScroll:true});
            return;
        }
        main.dataset.view = view(route.kind);
        main.scrollTop = 0;
        main.focus({preventScroll:true});
        if (route.kind === "queue") {
            if (!queueTarget(playback.get())) {
                main.innerHTML = `<p role="status">${tr("目前無法確認 TIDAL 佇列，請稍後重新開啟。", "Could not verify the TIDAL queue. Reopen it later.")}</p>`;
                return;
            }
            const queueAction = async intent => {
                if (signal.aborted || changed() || !queueTarget(playback.get()) || library && !library.canPlay()) {
                    throw new Error("Queue target unavailable");
                }
                return queue.queueAction(intent);
            };
            unmount = mountQueue(main,{queue:{...queue,queueAction},navigate,playback});
        } else if ((!source.provider || !account || account === "logged-out") &&
            !(library?.enabled() && (route.kind === "collection" || route.library))) {
            main.innerHTML = `<p role="status">${tr("尚未確認 NUC 的 TIDAL 登入，請確認主機的帳號狀態。", "Check the TIDAL sign-in on the NUC.")}</p>`;
        } else {
            const queueAction = async (intent,active) => {
                if (signal.aborted || changed()) return;
                if (library && !library.canPlay()) {
                    gate.click();
                    if (intent.kind === "append" || intent.kind === "insertNext")
                        throw new Error("Queue target unavailable");
                    return;
                }
                await queue.queueAction(intent,active);
                if ((intent.kind === "single" || intent.kind === "collection") && routes.current() === route)
                    navigate({kind:"now"});
            };
            unmount = mountBrowse(main,{route,catalog,navigate,queueAction,playback,favorites,library});
            if (route.kind === "search" && !route.query) main.querySelector("input").focus();
        }
    }

    // Handle one level of route history before the player's own Escape shortcut.
    listen(document,"keydown",event => {
        if (event.key === "Escape" && !event.defaultPrevented && !main.hidden && !find("dialog[open]")) {
            event.preventDefault();
            navigate({kind:"back"});
        }
    });
    let resumingQueue = false;
    listen(document,"visibilitychange",() => {
        if (!document.hidden) changed();
        else library?.background();
        resumingQueue = !document.hidden && routes.current().kind === "queue";
        playback.setVisible(!document.hidden);
    });
    listen(window,"catalog-change",changed);
    listen(window,"popstate",event => {
        if (changed()) return;
        find("dialog[open]")?.close();
        routes.pop(event.state);
    });
    listen(find("nav"),"click",event => {
        const tab = event.target.closest("button")?.dataset.nav;
        if (tab) navigate({kind:tab === "genre" ? "genres" : tab});
    });
    // A peer jump can arrive as a status change with no queue reorder event.
    let target = null, cursor = null, queueVersion = null, pendingTarget;
    const stopCursor = playback.subscribe(snapshot => {
        // Includes an events-only ready after a foreground resume.
        if (!document.hidden) library?.foreground(snapshot);
        const next = queueTarget(snapshot);
        // During resume, get() can withhold a target without publishing a
        // change. A queue opened then has no mounted view until ready arrives.
        const remount = routes.current().kind === "queue" && !!unmount !== !!next;
        // A selection may keep its target across preparation and commit.
        // Neither the track ID nor the target identifies the committed row.
        if (!remount && next === target && cursor === snapshot.queueIndex &&
            queueVersion === snapshot.queueVersion && pendingTarget === snapshot.pendingTarget) {
            // The foreground read may have rendered without move menus before
            // ready confirmed the same target. An outstanding read renders itself.
            if (resumingQueue && next) {
                resumingQueue = false;
                queue.redisplay();
            }
            return;
        }
        resumingQueue = false;
        cursor = snapshot.queueIndex;
        queueVersion = snapshot.queueVersion;
        pendingTarget = snapshot.pendingTarget;
        target = next;
        // Drop stale rows on loss of proof. Remounting after recovery reads the
        // current absolute cursor even when a peer replayed the same track ID.
        if (remount) {
            render();
            if (next) return;
        }
        queue.onQueueChange();
    });
    const stopPlayer = mountPlayer(player,{playback,navigate,request:send,account:nuc?.account,favorites});
    const stopSettings = mountSettings(find(".settings"),{playback,request:send,nucCatalog:!!nuc,host:()=>host,library});
    listen(gate,"click",()=>find(".ns-gear").click());
    find(".ns-gear").dataset.nav = "settings";
    find("dialog").dataset.view = "settings";
    const results = new MutationObserver(() => {
        if (main.dataset.view !== "search") return;
        const row = main.querySelector(".b-row");
        if (row) row.parentElement.dataset.results = "";
        else main.querySelector("[data-results]")?.removeAttribute("data-results");
    });
    results.observe(main,{subtree:true,childList:true});
    function dispose() {
        if (signal.aborted) return;
        motion.forEach(animation => animation.cancel());
        life.abort();
        results.disconnect();
        unmount?.();
        stopCursor();
        stopPlayer();
        stopSettings();
        favorites?.dispose();
        library?.dispose();
        if (nuc) nuc.dispose();
        queue.dispose();
        playback.stop();
    }
    listen(window,"pagehide",dispose);
    reset();
    playback.setVisible(!document.hidden);
    playback.start();
    return dispose;
}
