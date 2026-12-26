//! Decides which playback events and status replies may be trusted, and when to ask again.
//!
//! The host publishes a cursor for each change. While the cursors are contiguous the
//! remote applies them without reading the status, and a gap or a silence asks for it.

use crate::contract::{Repeat, Version};
use crate::json::{safe_int, seconds, text, truthy};
use serde_json::Value;
use std::collections::HashSet;

const RETRY_DELAY: f64 = 5000.0;
const HANDSHAKE_TIMEOUT: f64 = 6500.0;
const TAIL_RETRY_DELAY: f64 = 5000.0;

/// What an accepted event changes. Calls arrive in order, while the feed is busy.
pub trait Sink {
    fn refresh(&mut self);
    fn refresh_queue(&mut self, version: Option<String>);
    /// False if the change cannot be applied to what is shown. The status is read instead.
    fn apply_repeat(&mut self, repeat: Repeat) -> bool;
    fn apply_commit(&mut self, body: &Value, version: &Version);
    fn invalidate_dac(&mut self);
    /// False if the proof does not cover the device in use.
    fn apply_dac(&mut self, proof: &Value) -> bool;
    /// Open a stream whose events carry `id`. False if that failed.
    fn open_stream(&mut self, id: usize) -> bool;
    fn close_stream(&mut self);
}

/// The feed's state when a request was sent. Its reply is stale once that state is gone.
#[derive(Clone, Debug)]
pub struct Token {
    lifecycle: u64,
    epoch_generation: u64,
    fallback_generation: u64,
    serial: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Ack {
    Applied,
    Refresh,
    Stale,
}

struct Accepted {
    seq: u64,
    request: u64,
    pending: bool,
}

struct Announced {
    epoch: String,
    seq: u64,
    change: bool,
    events_only: bool,
    reason: Option<String>,
    seek_revision: Option<u64>,
    playback: Value,
}

struct Attempt {
    target: String,
    seek: Option<u64>,
    retry_at: f64,
}

#[derive(Default)]
pub struct Feed {
    active: bool,
    lifecycle: u64,
    request_serial: u64,
    epoch: Option<String>,
    epoch_generation: u64,
    fallback_generation: u64,
    needs_resume_snapshot: bool,
    retired: HashSet<String>,
    revision: Option<u64>,
    seek_revision: Option<u64>,
    status: Option<Accepted>,
    eligible: bool,
    streams: usize,
    stream: Option<usize>,
    announced: Option<Announced>,
    ready_after: u64,
    expires_at: f64,
    heartbeat_timeout: f64,
    retry_at: f64,
    reconnecting: bool,
    /// The epoch whose playback is covered by events alone.
    quiet_epoch: Option<String>,
    resume_ready: bool,
    reopen_on_demand: bool,
    conditional_transport: bool,
    /// The track and the target that commands on it must name.
    transport: Option<(String, String)>,
    tail_attempt: Option<Attempt>,
    dac_epoch: Option<String>,
    dac_ready: bool,
}

pub fn has_playback_target(body: &Value) -> bool {
    match body.get("playback_target") {
        Some(Value::Null) => true,
        Some(Value::String(target)) => !target.is_empty(),
        _ => false,
    }
}

fn steady(status: &Value) -> bool {
    status["source"] == "tidal"
        && status["playing"] == true
        && status["current_track_valid"] == true
        && status["playback_state"] == "playing"
        && truthy(&status["current_track_id"])
        && ["radio_mode", "tidal_memory_pending", "tidal_memory_preparing", "tidal_memory_target"]
            .iter()
            .chain(&["qobuz_replacement_pending", "prepared_output_error"])
            .all(|flag| !truthy(&status[*flag]))
        && status["prepared_output"]["actual"] == "source-pages"
        && seconds(&status["position"]).is_some()
        && seconds(&status["duration"]).is_some_and(|d| d > 0.0)
}

fn preparing(status: &Value) -> bool {
    status["source"] == "tidal"
        && status["current_track_valid"] == true
        && status["playing"] == false
        && status["tidal_memory_pending"] == true
        && truthy(&status["current_track_id"])
}

/// `String(v)` for the IDs a host sends.
fn plain(v: &Value) -> String {
    v.as_str().map_or_else(|| v.to_string(), str::to_owned)
}

impl Feed {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn start(&mut self) {
        self.active = true;
    }

    pub fn stop(&mut self, page: &mut dyn Sink) {
        self.active = false;
        self.lifecycle += 1;
        self.needs_resume_snapshot = self.epoch.is_some();
        self.resume_ready = false;
        let current =
            |seq: u64| Some(seq) == self.revision && self.announced.as_ref().is_none_or(|a| seq >= a.seq);
        if !self.quiet() || !self.eligible || !self.status.as_ref().is_some_and(|s| current(s.seq)) {
            self.status = None;
        }
        self.disconnect(false, 0.0, page);
    }

    /// Reopen the stream and let it confirm the state from before the pause.
    pub fn resume_from_events(&mut self, now: f64, page: &mut dyn Sink) -> bool {
        if !self.active
            || !self.needs_resume_snapshot
            || !self.quiet()
            || !self.eligible
            || self.status.is_none()
        {
            return false;
        }
        self.resume_ready = true;
        self.connect(now, page);
        true
    }

    /// Whether the last accepted status was one that events can keep current.
    pub fn eligible(&self) -> bool {
        self.eligible
    }

    pub fn allow_reconnect(&mut self) {
        self.retry_at = 0.0;
        self.resume_ready = false;
        self.reopen_on_demand = true;
    }

    pub fn needs_status(&self) -> bool {
        self.status.as_ref().is_none_or(|s| {
            Some(s.seq) < self.revision || self.announced.as_ref().is_some_and(|a| s.seq < a.seq)
        })
    }

    pub fn begin_request(&mut self) -> Token {
        self.request_serial += 1;
        Token {
            lifecycle: self.lifecycle,
            epoch_generation: self.epoch_generation,
            fallback_generation: self.fallback_generation,
            serial: self.request_serial,
        }
    }

    fn quiet(&self) -> bool {
        self.quiet_epoch.is_some() && self.quiet_epoch == self.epoch
    }

    fn disconnect(&mut self, retry: bool, now: f64, page: &mut dyn Sink) {
        if self.stream.take().is_some() {
            page.close_stream();
        }
        self.announced = None;
        self.ready_after = 0;
        self.retry_at = if retry { now + RETRY_DELAY } else { 0.0 };
        self.reconnecting = retry;
        if retry {
            self.fallback_generation += 1;
        }
        if std::mem::take(&mut self.dac_ready) && retry {
            page.invalidate_dac();
        }
    }

    fn change_epoch(&mut self, next: Option<&str>, page: &mut dyn Sink) {
        if self.dac_epoch.take().is_some() {
            page.invalidate_dac();
        }
        if let Some(old) = std::mem::replace(&mut self.epoch, next.map(str::to_owned)) {
            self.retired.insert(old);
        }
        self.epoch_generation += 1;
        self.revision = None;
        self.seek_revision = None;
        self.status = None;
        self.quiet_epoch = None;
        self.transport = None;
        self.tail_attempt = None;
    }

    /// The next cursor after a status that nothing else has superseded.
    fn contiguous(&self, epoch: &str, seq: u64, seek: Option<u64>) -> bool {
        self.announced.is_some()
            && self.epoch.as_deref() == Some(epoch)
            && self.status.as_ref().is_some_and(|s| {
                (self.eligible || s.pending)
                    && s.request > self.ready_after
                    && Some(s.seq) == self.revision
                    && seq == s.seq + 1
            })
            && (seek.is_none() || seek == self.seek_revision)
    }

    fn covered(&mut self, seq: u64) {
        self.revision = Some(seq);
        if let Some(status) = &mut self.status {
            status.seq = seq;
        }
    }

    fn observe_transport(&mut self, epoch: Option<&str>, body: &Value) {
        if epoch.is_none() || epoch != self.epoch.as_deref() || !has_playback_target(body) {
            return;
        }
        self.conditional_transport = true;
        let track = ["current_track_id", "track_id"].map(|key| &body[key]).into_iter().find(|v| truthy(v));
        self.transport = track
            .filter(|_| body["source"] == "tidal")
            .zip(body["playback_target"].as_str())
            .map(|(track, target)| (plain(track), target.to_owned()));
    }

    fn mark_quiet_if_covered(&mut self) {
        let covered = |a: &Announced| a.events_only && self.status.as_ref().is_some_and(|s| s.seq >= a.seq);
        if self.eligible && self.announced.as_ref().is_some_and(covered) {
            self.quiet_epoch = self.epoch.clone();
        }
    }

    /// What a command on this track must name. None if the host has not said.
    pub fn transport_target(&self, track: Option<&str>) -> Option<String> {
        let (id, target) = self.transport.as_ref().filter(|_| self.conditional_transport)?;
        (Some(id.as_str()) == track).then(|| target.clone())
    }

    pub fn receive(&mut self, stream: usize, cursor: &Value, now: f64, page: &mut dyn Sink) {
        if self.stream != Some(stream) {
            return;
        }
        let Some(epoch) = cursor["epoch"].as_str().filter(|e| !e.is_empty() && !self.retired.contains(*e))
        else {
            return;
        };
        let Some(seq) = safe_int(&cursor["seq"]) else {
            return;
        };
        match cursor["kind"].as_str() {
            Some("ready") => self.ready(epoch, seq, cursor, now, page),
            Some(kind @ ("heartbeat" | "change")) => {
                self.advance(kind == "change", epoch, seq, cursor, now, page)
            }
            _ => {}
        }
    }

    fn ready(&mut self, epoch: &str, seq: u64, cursor: &Value, now: f64, page: &mut dyn Sink) {
        let events_only = cursor["delivery"] == "events-only";
        let heartbeat = safe_int(&cursor["heartbeat_ms"]).filter(|ms| (100..=60000).contains(ms));
        if self.announced.is_some() || (!events_only && heartbeat.is_none()) {
            return;
        }
        if self.epoch.as_deref() != Some(epoch) {
            self.change_epoch(Some(epoch), page);
        }
        self.announce(epoch, seq, false, cursor);
        let resuming = std::mem::take(&mut self.resume_ready);
        self.heartbeat_timeout =
            heartbeat.filter(|_| !events_only).map_or(f64::INFINITY, |ms| ms as f64 * 2.0 + 1500.0);
        self.expires_at = now + self.heartbeat_timeout;
        if events_only {
            self.conditional_transport = true;
            self.mark_quiet_if_covered();
        } else {
            self.quiet_epoch = None;
            if self.reconnecting {
                self.ready_after = self.request_serial;
            }
        }
        self.dac_ready = events_only && cursor["dac_availability_watch"] == true;
        self.dac_epoch = self.epoch.clone().filter(|_| self.dac_ready);
        let known = self.status.as_ref().map(|s| (s.seq, s.request));
        if let Some((at, request)) = known.filter(|_| self.dac_ready) {
            if at == seq && request > self.ready_after {
                if let Some(proof) = cursor.get("dac_availability") {
                    Self::observe_dac(proof, page);
                }
            } else if at < seq {
                page.invalidate_dac();
            }
        }
        let stale = match known {
            None => true,
            Some((at, _)) => at < seq || (resuming && at != seq),
        };
        if stale || (!events_only && (self.reconnecting || resuming)) {
            page.refresh();
        }
        self.reconnecting = false;
    }

    fn announce(&mut self, epoch: &str, seq: u64, change: bool, cursor: &Value) {
        self.announced = Some(Announced {
            epoch: epoch.to_owned(),
            seq,
            change,
            events_only: cursor["delivery"] == "events-only",
            reason: text(&cursor["reason"]),
            seek_revision: safe_int(&cursor["seek_revision"]),
            playback: cursor["playback"].clone(),
        });
    }

    fn observe_dac(proof: &Value, page: &mut dyn Sink) -> bool {
        if proof.is_null() {
            page.invalidate_dac();
            return true;
        }
        truthy(proof) && page.apply_dac(proof)
    }

    fn advance(
        &mut self,
        change: bool,
        epoch: &str,
        seq: u64,
        cursor: &Value,
        now: f64,
        page: &mut dyn Sink,
    ) {
        let Some(last) = self.announced.as_ref().filter(|a| a.epoch == epoch && seq >= a.seq).map(|a| a.seq)
        else {
            return;
        };
        self.expires_at = now + self.heartbeat_timeout;
        if seq == last {
            return;
        }
        let skipped = seq > last.max(self.revision.unwrap_or(0)) + 1;

        self.announce(epoch, seq, change, cursor);
        let reason = cursor["reason"].as_str().filter(|_| change).unwrap_or_default();
        let seek = safe_int(&cursor["seek_revision"]);
        let compact =
            self.contiguous(epoch, seq, cursor.get("seek").map(|v| safe_int(v).unwrap_or(u64::MAX)));
        let dac_change = self.dac_ready && reason == "dac-availability";
        if dac_change
            && self.eligible
            && compact
            && cursor.get("dac_availability").is_some_and(|proof| Self::observe_dac(proof, page))
        {
            return self.covered(seq);
        }
        let behind = self.status.as_ref().is_none_or(|s| s.seq < seq);
        let lost =
            matches!(cursor["reason"].as_str(), Some("output-fault" | "output-lost" | "output-release"));
        if self.dac_ready && behind && (dac_change || skipped || lost) {
            page.invalidate_dac();
        }
        if reason == "repeat" && self.eligible && compact {
            if let Some(repeat) = Repeat::read(&cursor["repeat"]) {
                if page.apply_repeat(repeat) {
                    return self.covered(seq);
                }
            }
        }
        match reason {
            "queue-cleared" => page.refresh_queue(text(&cursor["queue_version"])),
            "queue-reorder" => page.refresh_queue(text(&cursor["queue_reorder"]["queue_version"])),
            _ => {}
        }
        let playback = &cursor["playback"];
        let whole = match reason {
            "track-committed" => steady(playback),
            "preparing" => preparing(playback),
            _ => false,
        };
        if whole
            && self.quiet()
            && compact
            && seek == self.seek_revision
            && has_playback_target(playback)
            && !playback["playback_target"].is_null()
        {
            let version = Version { epoch: epoch.to_owned(), seq, seek: seek.unwrap_or(0) };
            page.apply_commit(playback, &version);
            self.covered(seq);
            return self.observe_transport(Some(epoch), playback);
        }
        if self.status.as_ref().is_none_or(|s| s.seq < seq) {
            page.refresh();
        }
    }

    fn connect(&mut self, now: f64, page: &mut dyn Sink) {
        if !self.active
            || !self.eligible
            || self.status.is_none()
            || self.stream.is_some()
            || now < self.retry_at
        {
            return;
        }
        let id = self.streams;
        self.streams += 1;
        if page.open_stream(id) {
            self.stream = Some(id);
            self.expires_at = now + HANDSHAKE_TIMEOUT;
        } else {
            self.disconnect(true, now, page);
        }
    }

    pub fn stream_error(&mut self, stream: usize, now: f64, page: &mut dyn Sink) {
        if self.stream == Some(stream) {
            self.disconnect(true, now, page);
        }
    }

    /// Whether a reply is newer than everything shown. A versionless reply comes from an
    /// older host, and only a status may fall back to one.
    pub fn accept_snapshot(
        &mut self,
        request: &Token,
        cursor: Option<&Version>,
        allow_legacy_reset: bool,
        now: f64,
        page: &mut dyn Sink,
    ) -> bool {
        if !self.active || request.lifecycle != self.lifecycle {
            return false;
        }
        let Some(cursor) = cursor else {
            if request.epoch_generation != self.epoch_generation {
                return false;
            }
            if self.epoch.is_none() {
                return true;
            }
            if !allow_legacy_reset
                || self.announced.is_some()
                || (self.eligible && !self.reconnecting && !self.needs_resume_snapshot)
                || request.fallback_generation != self.fallback_generation
                || request.serial != self.request_serial
            {
                return false;
            }
            self.disconnect(false, now, page);
            self.change_epoch(None, page);
            return true;
        };
        if self.retired.contains(&cursor.epoch) {
            return false;
        }
        if self.epoch.as_ref() != Some(&cursor.epoch) {
            if self.epoch.is_some() && request.epoch_generation != self.epoch_generation {
                return false;
            }
            if self.stream.is_some() {
                let retry = !self.quiet();
                self.disconnect(retry, now, page);
            }
            self.change_epoch(Some(&cursor.epoch), page);
        }
        if Some(cursor.seq) < self.revision
            || Some(cursor.seek) < self.seek_revision
            || self.announced.as_ref().is_some_and(|a| cursor.seq < a.seq)
        {
            return false;
        }
        self.revision = Some(cursor.seq);
        self.seek_revision = Some(cursor.seek);
        true
    }

    /// Record an accepted status and decide whether events can take over from it.
    pub fn observe_status(
        &mut self,
        request: &Token,
        cursor: Option<&Version>,
        body: &Value,
        now: f64,
        page: &mut dyn Sink,
    ) {
        self.needs_resume_snapshot = false;
        self.resume_ready = false;
        self.observe_transport(cursor.map(|c| c.epoch.as_str()), body);
        // A guarded host publishes the selected job's progress and every terminal
        // outcome on the same stream, even before the first frame plays.
        let pending = &body["pending"];
        let selected = body["pending_guard_supported"] == true
            && preparing(body)
            && truthy(&body["playback_target"])
            && pending["target"] == body["playback_target"]
            && plain(&pending["trackId"]) == plain(&body["current_track_id"]);
        self.eligible = cursor.is_some() && (steady(body) || selected);
        if std::mem::take(&mut self.reopen_on_demand) {
            let ahead = |a: &Announced| a.events_only && cursor.is_some_and(|c| c.seq > a.seq);
            if self.eligible && self.announced.as_ref().is_some_and(ahead) {
                self.disconnect(false, now, page);
            }
        }
        let held = cursor.is_some() && self.quiet() && self.stream.is_some() && preparing(body);
        let Some(cursor) = cursor.filter(|_| self.eligible || held) else {
            self.status = None;
            return self.disconnect(false, now, page);
        };
        self.status = Some(Accepted { seq: cursor.seq, request: request.serial, pending: held });
        self.mark_quiet_if_covered();
        self.connect(now, page);
    }

    pub fn should_poll(&mut self, now: f64, page: &mut dyn Sink) -> bool {
        if self.resume_ready && (self.stream.is_none() || now >= self.expires_at) {
            self.resume_ready = false;
            self.disconnect(false, now, page);
            return true;
        }
        if !self.eligible {
            return true;
        }
        if self.quiet() {
            return false;
        }
        if self.stream.is_some() && now >= self.expires_at {
            self.disconnect(true, now, page);
        }
        self.connect(now, page);
        let current = self.announced.as_ref().zip(self.status.as_ref()).is_some_and(|(a, s)| {
            s.seq >= a.seq && Some(s.seq) >= self.revision && s.request > self.ready_after
        });
        !current
    }

    /// Whether the end of this track may be confirmed now, at most every five seconds.
    pub fn should_confirm_tail(&mut self, track: Option<&str>, now: f64) -> bool {
        if !self.active || !self.eligible || !self.quiet() {
            return false;
        }
        let Some(target) = self.transport_target(track) else {
            return false;
        };
        let waiting = |a: &Attempt| a.target == target && a.seek == self.seek_revision && now < a.retry_at;
        if self.tail_attempt.as_ref().is_some_and(waiting) {
            return false;
        }
        self.tail_attempt =
            Some(Attempt { target, seek: self.seek_revision, retry_at: now + TAIL_RETRY_DELAY });
        true
    }

    /// Whether the newest event already shows the target a late navigation reply names.
    pub fn confirmed_navigation(&self, request: &Token, cursor: &Version, target: &str) -> bool {
        let Some(newest) = self.announced.as_ref().filter(|a| a.change) else {
            return false;
        };
        let body = &newest.playback;
        self.active
            && request.lifecycle == self.lifecycle
            && request.epoch_generation == self.epoch_generation
            && self.epoch.as_ref() == Some(&cursor.epoch)
            && newest.seq > cursor.seq
            && Some(newest.seq) >= self.revision
            && newest.seek_revision.is_some()
            && newest.seek_revision >= self.seek_revision
            && !target.is_empty()
            && body["playback_target"] == target
            && match newest.reason.as_deref() {
                Some("preparing") => preparing(body),
                Some("track-committed") => steady(body),
                _ => false,
            }
    }

    pub fn accept_repeat(
        &mut self,
        request: &Token,
        cursor: &Version,
        repeat: Repeat,
        now: f64,
        page: &mut dyn Sink,
    ) -> Ack {
        let known = self.active
            && request.lifecycle == self.lifecycle
            && self.epoch.as_ref() == Some(&cursor.epoch)
            && self.announced.as_ref().is_none_or(|a| cursor.seq >= a.seq);
        if known {
            if self.eligible
                && self.contiguous(&cursor.epoch, cursor.seq, Some(cursor.seek))
                && page.apply_repeat(repeat)
            {
                self.covered(cursor.seq);
                return Ack::Applied;
            }
            if self.status.as_ref().is_some_and(|s| s.seq == cursor.seq)
                && Some(cursor.seq) == self.revision
                && Some(cursor.seek) == self.seek_revision
            {
                return Ack::Applied;
            }
        }
        if self.accept_snapshot(request, Some(cursor), false, now, page) {
            Ack::Refresh
        } else {
            Ack::Stale
        }
    }
}
