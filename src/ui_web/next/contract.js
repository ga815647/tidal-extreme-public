/** @typedef {{action:"seek",target:string,position:number} |
 * {action:"pause"|"resume"|"next"|"prev",target:string}} TransportIntent */
/** @typedef {{kind:"single"|"collection",tracks:object[],index:number,
 * context:{type:string,id:string,title:string}} |
 * {kind:"jump",index:number,cursor:number,version:string} |
 * {kind:"append"|"insertNext",tracks:object[],cursor:number,version:string,target:string} |
 * {kind:"moveEnd"|"moveNext",index:number,cursor:number,version:string,target:string}} QueueIntent */
/** @typedef {(intent:TransportIntent) => Promise<unknown>} Send */
/** @typedef {(intent:QueueIntent,active?:()=>boolean) => Promise<unknown>} QueueAction */

// Commands with an ambiguous outcome must never be replayed.
export class IntentError extends Error {
    /** @param {"conflict"|"unconfirmed"|"invalidQueue"|"emptyQueue"|"pendingQueue"} code */
    constructor(code, message = code) {
        super(message);
        this.code = code;
    }
}

const text = v => typeof v === "string" && v.trim() ? v : null;
const count = v => Number.isSafeInteger(v) && v >= 0 ? v : null;
const id = v => count(v) !== null ? String(v) : text(v);
const seconds = v => Number.isFinite(v) && v >= 0 ? v : null;
const positive = v => count(v) || null;
const bool = v => typeof v === "boolean" ? v : null;

function selectionReceipt(row) {
    const requestId = id(row?.requestId), trackId = id(row?.trackId);
    const occurrence = count(row?.occurrence);
    if (!requestId || !trackId || occurrence === null ||
        !["capacity","no_lossless","source","download","decode","output","device_lost"].includes(row.reason)) return null;
    return {requestId,trackId,occurrence,reason:row.reason};
}

function readVersion(v) {
    return text(v?.epoch) && count(v.seq) !== null && count(v.seek) !== null
        ? {epoch:v.epoch, seq:v.seq, seek:v.seek} : null;
}

function readDac(body, allowProof) {
    const driver = text(body.alsa_driver);
    const device = text(body.alsa_device);
    const selected = bool(body.output_selected);
    if (!device && selected === null) return null;
    const proof = body.dac_availability;
    const matches = allowProof && driver && device && selected !== false &&
        proof?.output_selected === true && proof.alsa_driver === driver &&
        proof.alsa_device === device && proof.dac_name === body.dac_name;
    const available = matches ? bool(proof.device_available) : null;
    return {driver, device, selected:matches ? true : selected, available,
        ...(selected === true && driver && device && body.dac_name !== device && text(body.dac_name)
            ? {configuredName:text(body.dac_name)} : {}),
        name:available ? text(proof.dac_name) : null};
}

function readPhase(body, position, duration, output) {
    const state = body.playback_state;
    if (body.prepared_output_error || state === "error" || state === "unavailable") return "error";
    if (body.tidal_memory_pending || state === "preparing" || state === "waiting_network") return "preparing";
    if (state === "idle") return "idle";
    if (body.current_track_valid !== true) return "confirming";
    if (state === "paused" && body.playing === false) return "paused";
    if (state !== "playing" || body.playing !== true || (duration && position >= duration)) return "confirming";
    // A binding can be reported before the first completed USB transfer.
    if (!output?.completedFrames) return "confirming";
    return "playing";
}

/** Normalize one accepted status or track-committed payload. No clock or cached metadata. */
export function normalize(body, version) {
    body = body ?? {};
    version = readVersion(version);
    const source = text(body.source);
    const trackId = id(body.current_track_id);
    const position = seconds(body.position);
    const duration = seconds(body.duration);
    const live = body.radio_mode === true || source === "radio" || body.context_type === "radio";
    const valid = source === "tidal" && !live && body.current_track_valid === true && !!trackId;
    const active = valid && !body.tidal_memory_pending && !body.prepared_output_error &&
        ["playing", "paused"].includes(body.playback_state);
    const route = active ? body.prepared_output : null;
    const outputGeneration = count(route?.generation);
    const output = outputGeneration !== null && text(route.actual) ? {
        actual:route.actual,
        completedFrames:route.completion_known === true ? count(route.completed_frames) : null,
        rate:positive(body.output_sample_rate), bitDepth:positive(body.output_bit_depth),
        channels:positive(body.output_channels)
    } : null;
    const phase = readPhase(body, position, duration, output);
    const target = version && valid && phase !== "idle" && phase !== "error"
        ? text(body.playback_target) : null;
    const quality = active ? body.tidal_source_quality : null;
    const aac = quality?.codec === "AAC";
    const bitrate = aac && positive(quality.bitrate_bps);
    const pending = source === "tidal" ? body.pending : null;
    return {
        version, target, trackId, phase, position, duration, source, live, output, outputGeneration,
        queueIndex:count(body.queue_index), queueVersion:text(body.queue_version),
        track:trackId ? {id:trackId, title:text(body.title), artist:text(body.artist),
            artistId:id(body.artist_id), album:text(body.album), albumId:id(body.album_id),
            cover:text(body.cover)} : null,
        sourceQuality:text(quality?.codec) ? {codec:quality.codec, rate:positive(quality.sample_rate),
            bitDepth:aac ? null : positive(quality.bit_depth),
            bitrateKbps:bitrate ? Math.round(bitrate / 1000) || null : null} : null,
        dac:readDac(body, !!version && phase === "playing" && output?.actual === "source-pages"),
        canSeek:!source ? null : !!(target && active && !pending && body.can_seek !== false &&
            duration && position !== null && (phase === "playing" || phase === "paused")),
        shuffle:bool(body.shuffle), repeat:["off","one","all"].includes(body.repeat) ? body.repeat : null,
        failedSelection:source === "tidal" ? selectionReceipt(body.failed_selection) : null,
        lastSkip:source === "tidal" ? selectionReceipt(body.last_skip) : null,
        pendingTarget:body.pending_guard_supported === true ? text(pending?.target) : undefined,
        pending:id(pending?.requestId) && id(pending.trackId) ? {
            requestId:id(pending.requestId), trackId:id(pending.trackId),
            occurrence:count(pending.occurrence), stage:text(pending.stage),
            ...(count(pending.index) !== null && {index:pending.index}),
            ...(text(pending.activity) && {activity:text(pending.activity)}),
            ...(count(pending.percent) !== null && pending.percent <= 100 && {percent:pending.percent}),
            title:text(pending.title), autoplay:bool(pending.autoplay)
        } : null
    };
}
