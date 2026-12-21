import {IntentError, normalize} from "./contract.js?v=7";

const actions = ["pause", "resume", "next", "prev", "seek"];
const eventsURL = "/api/playback/events?dac=1";

// tidal-playback-feed.js is loaded as a classic script before the page module.
// request follows fetch's Response contract, including playback cursor headers.
export function createPlayback({
    request = globalThis.fetch.bind(globalThis),
    openStream = globalThis.EventSource ? url => new EventSource(url) : null,
    network = globalThis, now = () => performance.now(), onQueueChange = () => {},
    onCatalogStatus = () => {}
} = {}) {
    const listeners = new Set();
    let snapshot = normalize(null, null);
    let observedAt = now();
    let held = null, expectedDacName = null;
    let started = false, visible = true, timer = null;
    let lifecycle = 0, reading = null, resuming = false;
    let cursor = null, confirmations = 0;
    let retryStatus = 0;
    const active = () => started && visible;

    function get() {
        if (resuming || !active()) {
            return {...snapshot, position:held ? held.position : snapshot.position,
                target:null, canSeek:false, phase:"confirming"};
        }
        return projected();
    }

    function projected() {
        if (snapshot.phase !== "playing" || snapshot.position === null) return snapshot;
        const position = snapshot.position + Math.max(0, now() - observedAt) / 1000;
        if (snapshot.duration && position >= snapshot.duration) {
            return {...snapshot, position:snapshot.duration, phase:"confirming", canSeek:false};
        }
        return {...snapshot, position};
    }

    function notify() {
        const value = get();
        for (const fn of listeners) fn(value);
    }

    function publish(body, version) {
        const next = normalize(body, version);
        retryStatus = 0;
        const previous = held ?? get();
        held = null;
        // normalize deliberately withholds the public name until a matching proof arrives.
        expectedDacName = typeof body.dac_name === "string" && body.dac_name.trim() ? body.dac_name : null;
        // A pending selection or mode change cannot reset the current clock.
        if (next.phase === "playing" && previous.phase === "playing" && next.target &&
            next.target === previous.target && next.version.epoch === previous.version.epoch &&
            next.version.seek === previous.version.seek && next.position !== null) {
            next.position = Math.max(next.position, previous.position);
        }
        if (next.target !== snapshot.target || next.outputGeneration !== snapshot.outputGeneration ||
            next.version?.epoch !== snapshot.version?.epoch || next.version?.seek !== snapshot.version?.seek) {
            confirmations = 0;
        }
        snapshot = next;
        observedAt = now();
        resuming = false;
        onCatalogStatus(body);
        notify();
    }

    // The classic compact callbacks for repeat and DAC carry no revision.
    // Keep their enclosing cursor only while the feed validates and applies it.
    function connect() {
        const source = openStream(eventsURL);
        let closed = false;
        return {
            close() { closed = true; source.close(); },
            addEventListener(type, receive) {
                if (type !== "cursor") return source.addEventListener(type, receive);
                source.addEventListener(type, event => {
                    if (closed) return;
                    try { cursor = JSON.parse(event.data); } catch { return; }
                    try {
                        receive(event);
                        if (!closed && resuming && cursor?.kind === "ready" && cursor.delivery === "events-only" &&
                            cursor.epoch === snapshot.version?.epoch && cursor.seq === snapshot.version.seq &&
                            !feed.needsStatus()) {
                            // A ready cursor can be current while a failed /status
                            // left our local transport target unconfirmed.
                            if (retryStatus) return retryOnNetwork();
                            held = null;
                            resuming = false;
                            notify();
                        }
                    } finally { cursor = null; }
                });
            }
        };
    }

    function compact(fields) {
        const version = !cursor || cursor.kind === "ready" || cursor.epoch !== snapshot.version?.epoch
            ? snapshot.version : {...snapshot.version, seq:cursor.seq};
        snapshot = {...snapshot, ...fields, version};
        notify();
        return true;
    }

    const feed = globalThis.createTidalPlaybackFeed({
        now, openStream:openStream && connect, refresh:refresh, refreshQueue:onQueueChange,
        applyTrackCommit(body, version) {
            cancelRead();
            publish(body, version);
            return true;
        },
        applyRepeat:repeat => compact({repeat}),
        invalidateDacAvailability() {
            if (snapshot.dac) compact({dac:{...snapshot.dac, name:null, available:null}});
        },
        applyDacAvailability(proof) {
            const dac = snapshot.dac;
            if (!dac || snapshot.phase !== "playing" || snapshot.output?.actual !== "source-pages" ||
                dac.selected === false || proof.output_selected !== true || !dac.device || !dac.driver ||
                dac.device !== proof.alsa_device || dac.driver !== proof.alsa_driver ||
                typeof proof.device_available !== "boolean" || !expectedDacName || proof.dac_name !== expectedDacName) {
                if (dac && dac.available !== null) {
                    snapshot = {...snapshot, dac:{...dac, name:null, available:null}};
                    notify();
                }
                return false;
            }
            return compact({dac:{...dac, selected:true, available:proof.device_available,
                name:proof.device_available ? expectedDacName : null}});
        }
    });

    async function read(url, signal = AbortSignal.timeout(6500)) {
        const response = await request(url, {cache:"no-store", signal});
        if (!response.ok) throw new IntentError("unconfirmed");
        return {body:await response.json(), version:globalThis.readTidalPlaybackVersion(response.headers)};
    }

    function cancelRead() {
        reading?.abort();
        reading = null;
    }

    let latestRead;
    function refresh() {
        latestRead = readStatus();
        return latestRead;
    }

    async function readStatus() {
        if (!active()) return false;
        const token = feed.beginRequest();
        cancelRead();
        const controller = new AbortController();
        reading = controller;
        try {
            const {body, version} = await read("/status", AbortSignal.any([controller.signal, AbortSignal.timeout(6500)]));
            if (reading !== controller) return false;
            if (!body || typeof body !== "object" || Array.isArray(body)) throw new IntentError("unconfirmed");
            if (!feed.acceptSnapshot(token, version, true)) {
                if (feed.needsStatus()) ++retryStatus;
                return false;
            }
            feed.observeStatus(token, version, body);
            publish(body, version);
            return true;
        } catch {
            if (reading === controller) {
                ++retryStatus;
                snapshot = {...get(), phase:"confirming", target:null, canSeek:false, dac:null};
                notify();
            }
            return false;
        } finally {
            if (reading === controller) reading = null;
        }
    }

    function tick() {
        const poll = feed.shouldPoll();
        if (reading) return;
        const value = get();
        const tail = value.duration && value.position >= value.duration;
        if (poll || (retryStatus > 0 && retryStatus < 3) || (tail && feed.shouldConfirmTail(value.trackId))) {
            void refresh();
        } else if (!resuming && !retryStatus && !tail && value.phase === "confirming" &&
            value.output && !value.output.completedFrames && confirmations < 3) {
            // A quiet track commit can precede the first completed transfer.
            ++confirmations;
            void refresh();
        } else if (snapshot.phase === "playing") {
            notify();
        }
    }

    function retryOnNetwork() {
        if (active() && retryStatus && !reading) void refresh();
    }

    function sync() {
        if (active() && timer === null) {
            network.addEventListener?.("online", retryOnNetwork);
            feed.start();
            timer = setInterval(tick, 1000);
            resuming = true;
            if (!feed.resumeFromEvents()) return refresh();
        } else if (!active() && timer !== null) {
            // Keep the original clock anchor for a matching ready, but freeze the
            // last visible position while the feed revalidates this occurrence.
            if (!resuming) held = projected();
            ++lifecycle;
            cancelRead();
            clearInterval(timer);
            timer = null;
            network.removeEventListener?.("online", retryOnNetwork);
            feed.stop();
        }
    }

    function current(target) {
        return active() && !resuming && (!feed.canResumeWithStatus() || !feed.needsStatus()) &&
            !!target && target === snapshot.target &&
            target === feed.transportIntent(snapshot.trackId)?.target;
    }

    async function recover(code, generation) {
        if (generation === lifecycle && active()) {
            feed.allowReconnect();
            await refresh();
        }
        throw new IntentError(code);
    }

    // A stream notification may supersede the read started by a command.
    // Follow the replacement without issuing another write, and only trust
    // a newer status for the same operation. Never follow a hidden page.
    async function readBack(generation, version, matches, stale = false) {
        const covered = () => active() && !resuming && generation === lifecycle &&
            snapshot.version && (!version || (version.epoch === snapshot.version.epoch &&
                snapshot.version.seq >= version.seq && snapshot.version.seek >= version.seek));
        if (stale && covered() && matches()) return true;
        let task = stale && reading ? latestRead : refresh();
        for (let i = 0; i < 3; i++) {
            const applied = await task;
            if (!active() || lifecycle !== generation) return false;
            if (task === latestRead) {
                if (!covered()) return false;
                // A track commit can also cancel the read without starting another.
                if (applied && !i && !stale) return true;
                return (applied || version && snapshot.version.seq > version.seq) && matches();
            }
            task = latestRead;
        }
        return false;
    }

    async function send({action, target, position}) {
        const generation = lifecycle;
        if (!current(target)) return recover("conflict", generation);
        if (!actions.includes(action) || (action === "seek" && (!get().canSeek ||
            !Number.isFinite(position) || position < 0 || position > snapshot.duration))) {
            throw new IntentError("unconfirmed");
        }
        const token = feed.beginRequest();
        let conflict = false;
        try {
            const reply = await globalThis.requestConditionalTidalTransport(async (url, options) => {
                const response = await request(url, {...options, signal:AbortSignal.timeout(6500)});
                conflict = response.status === 409;
                return response;
            }, action, target, position,
                action === "seek" ? undefined : snapshot.pendingTarget);
            const {body, version} = reply;
            const navigation = action === "next" || action === "prev";
            const accepted = body.accepted_target && body.accepted_target === body.playback_target;
            const reload = (action === "resume" || action === "seek") && body.tidal_memory_preparing === true;
            if (!body.ok || (body.accepted_target && !accepted) || (reload && (!accepted || body.playback_target === target)) ||
                (!navigation && !reload && body.playback_target !== target) ||
                version.epoch !== snapshot.version?.epoch) {
                return recover(conflict ? "conflict" : "unconfirmed", generation);
            }
            const stale = !feed.acceptSnapshot(token, version);
            if (stale) {
                if (navigation && accepted && feed.confirmedNavigationPlayback(token, version, body.accepted_target)) {
                    return reply;
                }
                if (navigation || reload) return recover("unconfirmed", generation);
            }
            // Transport replies are partial and cannot prove actual output.
            feed.allowReconnect();
            const matches = () => {
                if (navigation || reload) return !!accepted && snapshot.target === body.accepted_target;
                if (snapshot.target !== target || snapshot.version?.seek !== version.seek) return false;
                if (action === "seek") return true;
                if (snapshot.pending) return snapshot.pending.autoplay === (action === "resume");
                return snapshot.phase === (action === "pause" ? "paused" : "playing");
            };
            if (!await readBack(generation, version, matches, stale) ||
                (stale && !matches()) || (reload && snapshot.target !== body.accepted_target)) {
                throw new IntentError("unconfirmed");
            }
            return reply;
        } catch (error) {
            if (error instanceof IntentError) throw error;
            return recover(conflict ? "conflict" : "unconfirmed", generation);
        }
    }

    async function toggleMode(mode) {
        const generation = lifecycle;
        if (!["repeat", "shuffle"].includes(mode)) throw new IntentError("unconfirmed");
        if (!current(snapshot.target)) return recover("conflict", generation);
        const token = feed.beginRequest();
        let reply;
        try { reply = await read("/tidal/" + mode); }
        catch { return recover("unconfirmed", generation); }
        const {body, version} = reply;
        if (generation !== lifecycle) throw new IntentError("unconfirmed");
        const matches = () => snapshot[mode] === body[mode];
        let stale = false;
        if (mode === "repeat") {
            if (!version || version.epoch !== snapshot.version?.epoch || !["one","off","all"].includes(body?.repeat)) {
                return recover("unconfirmed", generation);
            }
            cursor = version;
            let result;
            try { result = feed.acceptRepeatAck(token, version, body.repeat); }
            finally { cursor = null; }
            stale = result === "stale";
            if (result === "applied" && matches()) return body;
        } else {
            if (typeof body?.shuffle !== "boolean") return recover("unconfirmed", generation);
            onQueueChange();
        }
        if (!await readBack(generation, version, matches, stale) || !matches()) {
            throw new IntentError("unconfirmed");
        }
        return body;
    }

    return {
        start() { started = true; return sync(); },
        stop() { started = false; sync(); },
        setVisible(value) { visible = value; return sync(); },
        get, send, toggleMode, refresh,
        subscribe(fn) {
            listeners.add(fn);
            return () => listeners.delete(fn);
        }
    };
}
