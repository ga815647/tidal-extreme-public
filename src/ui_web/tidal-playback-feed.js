"use strict";

function readTidalPlaybackVersion(headers) {
    var epoch = headers?.get("X-Srova-Playback-Epoch");
    var revision = headers?.get("X-Srova-Playback-Revision");
    var seekRevision = headers?.get("X-Srova-Playback-Seek-Revision");
    if (!epoch || !/^\d+$/.test(revision || "") || !/^\d+$/.test(seekRevision || "")) { return null; }
    var seq = Number(revision);
    var seek = Number(seekRevision);
    return Number.isSafeInteger(seq) && Number.isSafeInteger(seek) ? {epoch: epoch, seq: seq, seek: seek} : null;
}

function isTidalPlaybackFeedEligible(status) {
    return !!status && status.source === "tidal" && status.playing === true && status.current_track_valid === true &&
        status.playback_state === "playing" && !!status.current_track_id && !status.radio_mode &&
        !status.tidal_memory_pending && !status.tidal_memory_preparing && !status.tidal_memory_target &&
        !status.qobuz_replacement_pending && status.prepared_output?.actual === "source-pages" &&
        !status.prepared_output_error && Number.isFinite(status.position) && status.position >= 0 &&
        Number.isFinite(status.duration) && status.duration > 0;
}

function isTidalPlaybackFeedPreparing(status) {
    return status?.source === "tidal" && status.current_track_valid === true &&
        status.playing === false && status.tidal_memory_pending === true && !!status.current_track_id;
}

function tidalSelectionNotice(failed, skipped) {
    const tr = (zh, en) => globalThis.document?.documentElement.lang === "en" ? en : zh;
    const reasons = {capacity:tr("音訊記憶體不足", "Insufficient audio memory"), download:tr("下載失敗", "Download failed"), decode:tr("解碼失敗", "Decoding failed"),
        no_lossless:tr("此曲沒有可用的無損音源", "No lossless source for this track"), source:tr("無法取得完整音源", "Could not retrieve the complete track"),
        output:tr("輸出失敗", "Output failed"), device_lost:tr("裝置已中斷", "Device disconnected")};
    function describe(row, suffix) {
        if (!row || !/^[1-9][0-9]{0,19}$/.test(row.trackId) || !Object.hasOwn(reasons, row.reason)) return "";
        return "#" + row.trackId + " " + reasons[row.reason] + suffix;
    }
    return [describe(failed, ""), describe(skipped, tr("，已略過", ", skipped"))].filter(Boolean).join(" · ");
}

async function requestConditionalTidalTransport(fetchRequest, action, target, position, pendingTarget) {
    if (typeof target !== "string" || !target) { throw new Error("Playback target needs confirmation"); }
    var payload = {action: action, expected_target: target};
    // Undefined preserves the daily protocol. Null explicitly requires no pending selection.
    if (pendingTarget !== undefined) { payload.expected_pending_target = pendingTarget; }
    if (action === "seek") { payload.position = position; }
    var response = await fetchRequest("/api/playback/transport", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(payload)
    });
    var navigationConflict = (action === "next" || action === "prev") && response.status === 409;
    if (!response.ok && !navigationConflict) { throw new Error("Conditional playback command HTTP " + response.status); }
    var version = readTidalPlaybackVersion(response.headers);
    var body = await response.json();
    if (!version || typeof body?.ok !== "boolean" || !hasPlaybackTarget(body) ||
        (navigationConflict && (body.ok || body.error !== "playback_target_changed"))) {
        throw new Error("Playback command needs confirmation");
    }
    return {body: body, version: version};
}

function hasPlaybackTarget(body) {
    return !!body && Object.prototype.hasOwnProperty.call(body, "playback_target") &&
        (body.playback_target === null || (typeof body.playback_target === "string" && !!body.playback_target));
}

function createTidalPlaybackFeed(options) {
    var now = options.now;
    var active = false;
    var lifecycle = 0;
    var requestSerial = 0;
    var epoch = null;
    var epochGeneration = 0;
    var fallbackGeneration = 0;
    var needsResumeSnapshot = false;
    var retiredEpochs = new Set();
    var revision = -1;
    var seekRevision = -1;
    var status = null;
    var eligible = false;
    var stream = null;
    var announced = null;
    var readyAfter = 0;
    var expiresAt = 0;
    var heartbeatTimeout = 0;
    var retryAt = 0;
    var reconnecting = false;
    var retryDelay = 5000;
    var handshakeTimeout = 6500;
    var quietEpoch = null;
    var resumeReady = false;
    var reopenOnDemand = false;
    var conditionalTransportKnown = false;
    var transportTarget = null;
    var tailStatusAttempt = null;
    var tailRetryDelay = 5000;
    var dacWatchEpoch = null;
    var dacWatchReady = false;
    var dacWatchActive = false;
    var dacObservationGeneration = 0;
    var skipCachedDacReady = false;
    var pendingDacDemand = null;

    function updateDacWatch() {
        // An opted-in events-only epoch stays demand driven even if proof
        // becomes unknown or the connection closes.
        var watching = !!(active && eligible && status && (dacWatchEpoch === epoch ||
            (stream && !announced && status.dacCapable)));
        if (dacWatchActive !== watching) {
            dacWatchActive = watching;
            options.dacWatchChanged?.(watching);
        }
    }

    function invalidateDacObservation() {
        ++dacObservationGeneration;
        options.invalidateDacAvailability?.();
    }

    function applyDacObservation(proof) {
        if (proof === null) {
            invalidateDacObservation();
            return true;
        }
        if (!proof || !options.applyDacAvailability?.(proof)) { return false; }
        ++dacObservationGeneration;
        return true;
    }

    function isDacDemandCurrent(request) {
        return !!(active && eligible && dacWatchEpoch === epoch && dacWatchEpoch !== null &&
            request?.lifecycle === lifecycle && request.epochGeneration === epochGeneration &&
            request.dacObservationGeneration === dacObservationGeneration);
    }

    function disconnect(retry) {
        var hadDacWatch = dacWatchReady;
        if (stream) { stream.close(); }
        stream = null;
        announced = null;
        readyAfter = 0;
        retryAt = retry ? now() + retryDelay : 0;
        reconnecting = retry;
        if (retry) { ++fallbackGeneration; }
        dacWatchReady = false;
        skipCachedDacReady = false;
        if (retry && hadDacWatch) { invalidateDacObservation(); }
        updateDacWatch();
    }

    function changeEpoch(nextEpoch) {
        if (dacWatchEpoch !== null) { invalidateDacObservation(); }
        dacWatchEpoch = null;
        if (epoch !== null) { retiredEpochs.add(epoch); }
        epoch = nextEpoch;
        ++epochGeneration;
        revision = seekRevision = -1;
        status = null;
        quietEpoch = null;
        transportTarget = tailStatusAttempt = null;
    }

    function canApplyCompact(cursor) {
        return announced && status && (eligible || status.pending) &&
            cursor.epoch === epoch && status.request > readyAfter && status.seq === revision &&
            cursor.seq === status.seq + 1 && (cursor.seek === undefined || cursor.seek === seekRevision);
    }

    function canApplyCompactRepeat(cursor, mode) {
        return eligible && ["off", "all", "one"].includes(mode) && canApplyCompact(cursor) && options.applyRepeat(mode);
    }

    function observeTransportTarget(cursor, body) {
        if (cursor?.epoch !== epoch || !hasPlaybackTarget(body)) { return; }
        conditionalTransportKnown = true;
        var trackId = body.current_track_id || body.track_id;
        transportTarget = body.source === "tidal" && trackId && body.playback_target ?
            {trackId: String(trackId), value: body.playback_target} : null;
    }

    function markQuietIfCovered() {
        if (eligible && announced?.delivery === "events-only" && status && status.seq >= announced.seq) {
            quietEpoch = epoch;
        }
    }

    function transportIntent(trackId) {
        if (!conditionalTransportKnown) { return null; }
        return {target: transportTarget?.trackId === String(trackId || "") ? transportTarget.value : null};
    }

    function receive(source, event) {
        if (source !== stream) { return; }
        var cursor;
        try { cursor = JSON.parse(event.data); } catch (_) { return; }
        if (!cursor || typeof cursor.epoch !== "string" || !cursor.epoch || retiredEpochs.has(cursor.epoch) ||
            !Number.isSafeInteger(cursor.seq) || cursor.seq < 0) { return; }
        if (cursor.kind === "ready") {
            var eventsOnly = cursor.delivery === "events-only";
            if (announced || (!eventsOnly && (!Number.isSafeInteger(cursor.heartbeat_ms) ||
                cursor.heartbeat_ms < 100 || cursor.heartbeat_ms > 60000))) { return; }
            if (cursor.epoch !== epoch) { changeEpoch(cursor.epoch); }
            announced = cursor;
            var resumingCached = resumeReady;
            resumeReady = false;
            heartbeatTimeout = eventsOnly ? Infinity : cursor.heartbeat_ms * 2 + 1500;
            expiresAt = now() + heartbeatTimeout;
            if (eventsOnly) {
                conditionalTransportKnown = true;
                markQuietIfCovered();
            } else {
                quietEpoch = null;
                if (reconnecting) { readyAfter = requestSerial; }
            }
            dacWatchReady = eventsOnly && cursor.dac_availability_watch === true;
            dacWatchEpoch = dacWatchReady ? epoch : null;
            if (dacWatchReady && status && status.seq === cursor.seq && status.request > readyAfter &&
                !skipCachedDacReady && cursor.dac_availability !== undefined) {
                applyDacObservation(cursor.dac_availability);
            } else if (dacWatchReady && status && status.seq < cursor.seq) {
                invalidateDacObservation();
            }
            skipCachedDacReady = false;
            updateDacWatch();
            if (dacWatchReady && eligible && status && status.seq >= cursor.seq) {
                options.dacReady?.();
            }
            if ((!eventsOnly && (reconnecting || resumingCached)) || !status || status.seq < announced.seq ||
                (resumingCached && status.seq !== announced.seq)) { options.refresh(); }
            reconnecting = false;
            return;
        }
        if (!announced || cursor.epoch !== announced.epoch || cursor.seq < announced.seq ||
            (cursor.kind !== "heartbeat" && cursor.kind !== "change")) { return; }
        expiresAt = now() + heartbeatTimeout;
        if (cursor.seq === announced.seq) { return; }
        var skipped = cursor.seq > Math.max(announced.seq, revision) + 1;
        announced = cursor;
        var dacChange = dacWatchReady && cursor.kind === "change" && cursor.reason === "dac-availability";
        if (dacChange && eligible && canApplyCompact(cursor) && applyDacObservation(cursor.dac_availability)) {
            status.seq = revision = cursor.seq;
            return;
        }
        if (dacWatchReady && (!status || status.seq < cursor.seq) &&
            (dacChange || skipped || ["output-fault", "output-lost", "output-release"].includes(cursor.reason))) {
            invalidateDacObservation();
        }
        if (cursor.kind === "change" && cursor.reason === "repeat" && canApplyCompactRepeat(cursor, cursor.repeat)) {
            status.seq = revision = cursor.seq;
            return;
        }
        if (cursor.kind === "change" && cursor.reason === "queue-cleared") {
            options.refreshQueue?.(cursor.queue_version);
        }
        if (cursor.kind === "change" && cursor.reason === "queue-reorder") {
            if (canApplyCompact(cursor) && cursor.seek_revision === seekRevision &&
                options.applyQueueReorder?.(cursor.queue_reorder)) {
                status.seq = revision = cursor.seq;
                return;
            }
            options.refreshQueue?.(cursor.queue_reorder?.queue_version);
        }
        if (cursor.kind === "change" && quietEpoch === epoch && canApplyCompact(cursor) &&
            cursor.seek_revision === seekRevision && hasPlaybackTarget(cursor.playback) && cursor.playback.playback_target &&
            ((cursor.reason === "track-committed" && isTidalPlaybackFeedEligible(cursor.playback)) ||
                (cursor.reason === "preparing" && isTidalPlaybackFeedPreparing(cursor.playback)))) {
            var version = {epoch: epoch, seq: cursor.seq, seek: seekRevision};
            if (options.applyTrackCommit?.(cursor.playback, version)) {
                status.seq = revision = cursor.seq;
                observeTransportTarget(version, cursor.playback);
                return;
            }
        }
        if (!status || status.seq < announced.seq) { options.refresh(); }
    }

    function connect() {
        if (!options.openStream || !active || !eligible || !status || stream || now() < retryAt) { return; }
        try {
            var source = options.openStream();
            stream = source;
            expiresAt = now() + handshakeTimeout;
            source.addEventListener("cursor", function(event) { receive(source, event); });
            source.addEventListener("error", function() {
                if (source === stream) { disconnect(true); }
            });
        } catch (_) {
            disconnect(true);
        }
    }

    function acceptSnapshot(request, cursor, allowLegacyReset) {
        if (!active || !request || request.lifecycle !== lifecycle) { return false; }
        if (!cursor) {
            if (request.epochGeneration !== epochGeneration) { return false; }
            if (epoch === null) { return true; }
            // A fresh status can discover a rollback after this stream stopped proving the instance.
            if (!allowLegacyReset || announced || (eligible && !reconnecting && !needsResumeSnapshot) ||
                request.fallbackGeneration !== fallbackGeneration || request.serial !== requestSerial) { return false; }
            disconnect(false);
            changeEpoch(null);
            return true;
        }
        if (retiredEpochs.has(cursor.epoch)) { return false; }
        if (cursor.epoch !== epoch) {
            if (epoch !== null && request.epochGeneration !== epochGeneration) { return false; }
            if (stream) { disconnect(quietEpoch !== epoch); }
            changeEpoch(cursor.epoch);
        }
        if (cursor.seq < revision || cursor.seek < seekRevision || (announced && cursor.seq < announced.seq)) { return false; }
        revision = cursor.seq;
        seekRevision = cursor.seek;
        return true;
    }

    return {
        start: function() { active = true; updateDacWatch(); },
        stop: function() {
            active = false;
            ++lifecycle;
            needsResumeSnapshot = epoch !== null;
            resumeReady = false;
            if (quietEpoch === null || quietEpoch !== epoch || !eligible || !status ||
                status.seq !== revision || (announced && status.seq < announced.seq)) { status = null; }
            disconnect(false);
        },
        resumeFromEvents: function() {
            if (!active || !needsResumeSnapshot || quietEpoch === null || quietEpoch !== epoch || !eligible || !status) {
                return false;
            }
            resumeReady = true;
            connect();
            return true;
        },
        canResumeWithStatus: function() { return eligible; },
        watchesDacAvailability: function() { return dacWatchActive; },
        beginDacDemand: function() {
            if (!dacWatchActive) { return null; }
            if (!dacWatchReady || !status || status.seq < announced.seq) {
                skipCachedDacReady = true;
                return null;
            }
            pendingDacDemand = {lifecycle: lifecycle, epochGeneration: epochGeneration,
                dacObservationGeneration: ++dacObservationGeneration, revision: revision};
            return pendingDacDemand;
        },
        reconnectDacOnDemand: function() {
            if (dacWatchActive && !stream) {
                retryAt = 0;
                connect();
            }
        },
        isDacDemandCurrent: isDacDemandCurrent,
        acceptDacDemand: function(request, cursor) {
            return !!(isDacDemandCurrent(request) && cursor?.epoch === epoch &&
                cursor.seq >= revision && (!announced || cursor.seq >= announced.seq));
        },
        finishDacDemand: function(request) {
            if (request !== pendingDacDemand) { return; }
            if (isDacDemandCurrent(request)) { ++dacObservationGeneration; }
            pendingDacDemand = null;
        },
        mayApplyDacObservation: function(request, cursor) {
            return request?.dacObservationGeneration === dacObservationGeneration &&
                (!isDacDemandCurrent(pendingDacDemand) || cursor?.seq > pendingDacDemand.revision);
        },
        allowReconnect: function() {
            retryAt = 0;
            resumeReady = false;
            reopenOnDemand = true;
        },
        needsStatus: function() { return !status || status.seq < revision || (announced && status.seq < announced.seq); },
        observeSeekAck: function(cursor, body, target) {
            if (!eligible || quietEpoch !== epoch || !status || !transportTarget || transportTarget.value !== target ||
                body.playback_target !== target || String(body.current_track_id) !== transportTarget.trackId ||
                !body.ok || body.playing !== true || !Number.isFinite(body.position) || body.position < 0 ||
                cursor.epoch !== epoch || cursor.seq !== revision || cursor.seek !== cursor.seq ||
                cursor.seq > status.seq + 1 || (announced && cursor.seq < announced.seq)) { return false; }
            status.seq = revision;
            return true;
        },
        shouldPoll: function() {
            if (resumeReady && (!stream || now() >= expiresAt)) {
                resumeReady = false;
                disconnect(false);
                return true;
            }
            if (!eligible) { return true; }
            if (quietEpoch !== null && quietEpoch === epoch) { return false; }
            if (stream && now() >= expiresAt) { disconnect(true); }
            connect();
            return !(announced && status && status.seq >= announced.seq && status.seq >= revision && status.request > readyAfter);
        },
        observeTransportTarget: observeTransportTarget,
        transportIntent: transportIntent,
        shouldConfirmTail: function(trackId) {
            if (!active || !eligible || quietEpoch === null || quietEpoch !== epoch) { return false; }
            var target = transportIntent(trackId)?.target;
            if (!target) { return false; }
            var time = now();
            if (tailStatusAttempt?.target === target && tailStatusAttempt.seek === seekRevision &&
                time < tailStatusAttempt.retryAt) { return false; }
            tailStatusAttempt = {target: target, seek: seekRevision, retryAt: time + tailRetryDelay};
            return true;
        },
        beginRequest: function() {
            return {lifecycle: lifecycle, epochGeneration: epochGeneration,
                fallbackGeneration: fallbackGeneration, serial: ++requestSerial,
                dacObservationGeneration: dacObservationGeneration};
        },
        acceptSnapshot: acceptSnapshot,
        confirmedNavigationPlayback: function(request, cursor, target) {
            if (!active || request?.lifecycle !== lifecycle || request.epochGeneration !== epochGeneration ||
                cursor?.epoch !== epoch || announced?.kind !== "change" || announced.seq <= cursor.seq || announced.seq < revision ||
                !Number.isSafeInteger(announced.seek_revision) || announced.seek_revision < seekRevision ||
                !target || announced.playback?.playback_target !== target) { return null; }
            var body = announced.playback;
            if (!((announced.reason === "preparing" && isTidalPlaybackFeedPreparing(body)) ||
                (announced.reason === "track-committed" && isTidalPlaybackFeedEligible(body)))) { return null; }
            return {body: body, version: {epoch: epoch, seq: announced.seq, seek: announced.seek_revision}};
        },
        acceptRepeatAck: function(request, cursor, mode) {
            if (active && request?.lifecycle === lifecycle && cursor.epoch === epoch &&
                (!announced || cursor.seq >= announced.seq)) {
                if (canApplyCompactRepeat(cursor, mode)) {
                    status.seq = revision = cursor.seq;
                    return "applied";
                }
                if (status && cursor.seq === status.seq && cursor.seq === revision && cursor.seek === seekRevision) { return "applied"; }
            }
            return acceptSnapshot(request, cursor) ? "refresh" : "stale";
        },
        observeStatus: function(request, cursor, body) {
            needsResumeSnapshot = false;
            resumeReady = false;
            observeTransportTarget(cursor, body);
            // A guarded host publishes the selected job's progress and every
            // terminal outcome on the same stream, even before the first OUT.
            var selectedJob = body?.pending_guard_supported === true &&
                isTidalPlaybackFeedPreparing(body) && !!body.playback_target &&
                body.pending?.target === body.playback_target &&
                String(body.pending.trackId) === String(body.current_track_id);
            eligible = !!cursor && (isTidalPlaybackFeedEligible(body) || selectedJob);
            if (reopenOnDemand) {
                reopenOnDemand = false;
                if (eligible && announced?.delivery === "events-only" && cursor.seq > announced.seq) {
                    disconnect(false);
                }
            }
            var pending = !!cursor && quietEpoch === epoch && stream && isTidalPlaybackFeedPreparing(body);
            if (!eligible && !pending) {
                status = null;
                disconnect(false);
                return;
            }
            status = {seq: cursor.seq, request: request.serial, pending: !!pending,
                dacCapable: body.dac_availability !== undefined};
            markQuietIfCovered();
            connect();
            updateDacWatch();
        }
    };
}
