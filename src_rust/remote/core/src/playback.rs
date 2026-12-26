//! The playback state every screen shows, and the commands that change it.

use crate::contract::{normalize, IntentError, PendingTarget, Phase, Repeat, Snapshot, Version};
use crate::feed::{Ack, Feed, Sink, Token};
use crate::io::{AbortHandle, AbortSignal, Host, Request, Stream, StreamEvent, Timer};
use crate::json::{parse, text};
use crate::listen::{Listeners, Subscription};
use crate::transport::{conditional, read_version, Action, Reply, STATUS_TIMEOUT};
use futures::future::{FutureExt, LocalBoxFuture, Shared};
use serde_json::Value;
use std::cell::RefCell;
use std::rc::{Rc, Weak};

const EVENTS: &str = "/api/playback/events?dac=1";

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Repeat,
    Shuffle,
}

/// What to tell the page once the state is no longer borrowed.
enum Effect {
    Notify,
    Status(Value),
    Refresh,
    Queue(Option<String>),
}

struct Cursor {
    ready: bool,
    epoch: String,
    seq: u64,
}

/// The accepted state and the clock it is projected from.
struct View {
    snapshot: Snapshot,
    observed_at: f64,
    held: Option<Snapshot>,
    expected_dac: Option<String>,
    resuming: bool,
    confirmations: u8,
    retries: u8,
    /// The event being applied. Repeat and DAC changes carry no revision of their own.
    cursor: Option<Cursor>,
    effects: Vec<Effect>,
    /// The open connection and its id. Events of an earlier one are ignored.
    stream: Option<(usize, Stream)>,
    open: Rc<dyn Fn(usize) -> Option<Stream>>,
}

struct Inner {
    feed: Feed,
    view: View,
    started: bool,
    visible: bool,
    timer: Option<Timer>,
    lifecycle: u64,
    reading: Option<(u64, AbortHandle)>,
    latest: Option<Read>,
    reads: u64,
}

struct Shell {
    host: Rc<dyn Host>,
    inner: RefCell<Inner>,
    listeners: Listeners<Snapshot>,
    on_queue: Rc<dyn Fn(Option<String>)>,
    on_status: Rc<dyn Fn(&Value)>,
}

/// One status read. Every holder sees the same result.
#[derive(Clone)]
struct Read {
    id: u64,
    done: Shared<LocalBoxFuture<'static, bool>>,
}

#[derive(Clone)]
pub struct Playback(Rc<Shell>);

impl View {
    fn projected(&self, now: f64) -> Snapshot {
        let mut s = self.snapshot.clone();
        if s.phase == Phase::Playing {
            if let Some(position) = s.position {
                let position = position + (now - self.observed_at).max(0.0) / 1000.0;
                s.position = Some(position);
                if let Some(end) = s.duration.filter(|&d| d > 0.0 && position >= d) {
                    s.position = Some(end);
                    s.phase = Phase::Confirming;
                    s.can_seek = Some(false);
                }
            }
        }
        s
    }

    fn publish(&mut self, body: &Value, version: Option<Version>, previous: Snapshot, now: f64) {
        let mut next = normalize(body, version);
        self.retries = 0;
        self.held = None;
        // The public name is withheld until a matching proof arrives.
        self.expected_dac = text(&body["dac_name"]);
        let key = |s: &Snapshot| s.version.as_ref().map(|v| (v.epoch.clone(), v.seek));
        // A pending selection or mode change cannot reset the current clock.
        if next.phase == Phase::Playing
            && previous.phase == Phase::Playing
            && next.target.is_some()
            && next.target == previous.target
            && key(&next) == key(&previous)
        {
            next.position = next.position.map(|p| p.max(previous.position.unwrap_or(0.0)));
        }
        let old = &self.snapshot;
        if next.target != old.target
            || next.output_generation != old.output_generation
            || key(&next) != key(old)
        {
            self.confirmations = 0;
        }
        self.snapshot = next;
        self.observed_at = now;
        self.resuming = false;
        self.effects.push(Effect::Status(body.clone()));
        self.effects.push(Effect::Notify);
    }

    fn compact(&mut self) {
        if let (Some(cursor), Some(version)) = (&self.cursor, &mut self.snapshot.version) {
            if !cursor.ready && cursor.epoch == version.epoch {
                version.seq = cursor.seq;
            }
        }
        self.effects.push(Effect::Notify);
    }
}

/// The feed's view of the page, with the clock of the event being handled.
struct Page<'a> {
    view: &'a mut View,
    reading: &'a mut Option<(u64, AbortHandle)>,
    now: f64,
    active: bool,
}

impl Sink for Page<'_> {
    fn refresh(&mut self) {
        self.view.effects.push(Effect::Refresh);
    }

    fn refresh_queue(&mut self, version: Option<String>) {
        self.view.effects.push(Effect::Queue(version));
    }

    fn apply_repeat(&mut self, repeat: Repeat) -> bool {
        self.view.snapshot.repeat = Some(repeat);
        self.view.compact();
        true
    }

    fn apply_commit(&mut self, body: &Value, version: &Version) {
        cancel(self.reading);
        let previous = self.view.held.clone().unwrap_or_else(|| shown(self.view, self.active, self.now));
        self.view.publish(body, Some(version.clone()), previous, self.now);
    }

    fn invalidate_dac(&mut self) {
        if let Some(dac) = &mut self.view.snapshot.dac {
            dac.name = None;
            dac.available = None;
            self.view.compact();
        }
    }

    fn apply_dac(&mut self, proof: &Value) -> bool {
        let view = &mut *self.view;
        let audible = view.snapshot.phase == Phase::Playing
            && view.snapshot.output.as_ref().is_some_and(|o| o.actual == "source-pages");
        let Some(dac) = &mut view.snapshot.dac else {
            return false;
        };
        let available = proof["device_available"].as_bool();
        let matches = audible
            && dac.selected != Some(false)
            && proof["output_selected"] == true
            && dac.device.is_some()
            && dac.driver.is_some()
            && proof["alsa_device"].as_str() == dac.device.as_deref()
            && proof["alsa_driver"].as_str() == dac.driver.as_deref()
            && available.is_some()
            && view.expected_dac.is_some()
            && proof["dac_name"].as_str() == view.expected_dac.as_deref();
        if !matches {
            if dac.available.is_some() {
                dac.name = None;
                dac.available = None;
                view.effects.push(Effect::Notify);
            }
            return false;
        }
        dac.selected = Some(true);
        dac.available = available;
        dac.name = view.expected_dac.clone().filter(|_| available == Some(true));
        view.compact();
        true
    }

    fn open_stream(&mut self, id: usize) -> bool {
        self.view.stream = (self.view.open)(id).map(|stream| (id, stream));
        self.view.stream.is_some()
    }

    fn close_stream(&mut self) {
        self.view.stream = None;
    }
}

fn cancel(reading: &mut Option<(u64, AbortHandle)>) {
    if let Some((_, handle)) = reading.take() {
        handle.abort();
    }
}

fn shown(view: &View, active: bool, now: f64) -> Snapshot {
    if active && !view.resuming {
        return view.projected(now);
    }
    // Nothing on screen may be acted on until the host confirms it again.
    Snapshot {
        position: view.held.as_ref().map_or(view.snapshot.position, |held| held.position),
        target: None,
        can_seek: Some(false),
        phase: Phase::Confirming,
        ..view.snapshot.clone()
    }
}

impl Inner {
    fn active(&self) -> bool {
        self.started && self.visible
    }

    fn get(&self, now: f64) -> Snapshot {
        shown(&self.view, self.active(), now)
    }

    /// Run the feed against the rest of the state.
    fn with_feed<T>(&mut self, now: f64, work: impl FnOnce(&mut Feed, &mut Page) -> T) -> T {
        let active = self.active();
        let mut page = Page { view: &mut self.view, reading: &mut self.reading, now, active };
        work(&mut self.feed, &mut page)
    }

    fn current(&self, target: &str) -> bool {
        let snapshot = &self.view.snapshot;
        self.active()
            && !self.view.resuming
            && (!self.feed.eligible() || !self.feed.needs_status())
            && !target.is_empty()
            && snapshot.target.as_deref() == Some(target)
            && self.feed.transport_target(snapshot.track_id.as_deref()).as_deref() == Some(target)
    }
}

impl Playback {
    /// `on_queue` hears of queue changes and `on_status` sees each accepted body first.
    pub fn new(
        host: Rc<dyn Host>,
        on_queue: Rc<dyn Fn(Option<String>)>,
        on_status: Rc<dyn Fn(&Value)>,
    ) -> Self {
        Self(Rc::new_cyclic(|shell: &Weak<Shell>| {
            let (shell, opener) = (shell.clone(), host.clone());
            let open = move |id: usize| {
                let shell = shell.clone();
                let on_event = move |event: StreamEvent| {
                    if let Some(shell) = shell.upgrade() {
                        Playback(shell).receive(id, event);
                    }
                };
                opener.open_events(EVENTS, Rc::new(on_event))
            };
            Shell {
                inner: RefCell::new(Inner {
                    feed: Feed::new(),
                    view: View {
                        snapshot: normalize(&Value::Null, None),
                        observed_at: host.now(),
                        held: None,
                        expected_dac: None,
                        resuming: false,
                        confirmations: 0,
                        retries: 0,
                        cursor: None,
                        effects: Vec::new(),
                        stream: None,
                        open: Rc::new(open),
                    },
                    started: false,
                    visible: true,
                    timer: None,
                    lifecycle: 0,
                    reading: None,
                    latest: None,
                    reads: 0,
                }),
                host,
                listeners: Listeners::default(),
                on_queue,
                on_status,
            }
        }))
    }

    pub fn get(&self) -> Snapshot {
        self.0.inner.borrow().get(self.0.host.now())
    }

    pub fn subscribe(&self, listener: Rc<dyn Fn(&Snapshot)>) -> Subscription {
        self.0.listeners.add(listener)
    }

    fn notify(&self) {
        self.0.listeners.call(&self.get());
    }

    /// Change the state, then act on what the change asked for.
    fn update<T>(&self, work: impl FnOnce(&mut Inner, f64) -> T) -> T {
        let now = self.0.host.now();
        let result = work(&mut self.0.inner.borrow_mut(), now);
        loop {
            let effects = std::mem::take(&mut self.0.inner.borrow_mut().view.effects);
            if effects.is_empty() {
                return result;
            }
            for effect in effects {
                match effect {
                    Effect::Notify => self.notify(),
                    Effect::Status(body) => (self.0.on_status)(&body),
                    Effect::Refresh => drop(self.read_status()),
                    Effect::Queue(version) => (self.0.on_queue)(version),
                }
            }
        }
    }

    fn receive(&self, id: usize, event: StreamEvent) {
        let StreamEvent::Cursor(data) = event else {
            return self
                .update(|inner, now| inner.with_feed(now, |feed, page| feed.stream_error(id, now, page)));
        };
        let open = |inner: &Inner| inner.view.stream.as_ref().is_some_and(|(open, _)| *open == id);
        let Some(cursor) = parse(&data).ok().filter(|_| open(&self.0.inner.borrow())) else {
            return;
        };
        let ready = cursor["kind"] == "ready";
        let seq = crate::json::safe_int(&cursor["seq"]);
        self.update(|inner, now| {
            inner.view.cursor = cursor["epoch"].as_str().zip(seq).map(|(epoch, seq)| Cursor {
                ready,
                epoch: epoch.to_owned(),
                seq,
            });
            inner.with_feed(now, |feed, page| feed.receive(id, &cursor, now, page));
            inner.view.cursor = None;
        });
        let unlocked = self.update(|inner, _| {
            let same = inner
                .view
                .snapshot
                .version
                .as_ref()
                .is_some_and(|v| cursor["epoch"].as_str() == Some(&v.epoch) && seq == Some(v.seq));
            if !ready
                || cursor["delivery"] != "events-only"
                || !same
                || !open(inner)
                || !inner.view.resuming
                || inner.feed.needs_status()
            {
                return false;
            }
            // A ready cursor can be current while a failed read left the target unconfirmed.
            if inner.view.retries > 0 {
                return true;
            }
            inner.view.held = None;
            inner.view.resuming = false;
            inner.view.effects.push(Effect::Notify);
            false
        });
        if unlocked {
            self.network_online();
        }
    }

    /// Ask the host again after a failed read, for example once the network returns.
    pub fn network_online(&self) {
        let retry = {
            let inner = self.0.inner.borrow();
            inner.active() && inner.view.retries > 0 && inner.reading.is_none()
        };
        if retry {
            drop(self.read_status());
        }
    }

    /// Read the status now. The future resolves to whether the reply was applied.
    pub fn refresh(&self) -> LocalBoxFuture<'static, bool> {
        self.read_status().done.boxed_local()
    }

    fn read_status(&self) -> Read {
        let (id, started) = {
            let mut inner = self.0.inner.borrow_mut();
            inner.reads += 1;
            let id = inner.reads;
            if inner.active() {
                let token = inner.feed.begin_request();
                cancel(&mut inner.reading);
                let handle = AbortHandle::new();
                let signal = handle.signal();
                inner.reading = Some((id, handle));
                (id, Some((token, signal)))
            } else {
                (id, None)
            }
        };
        let done: LocalBoxFuture<'static, bool> = match started {
            Some((token, signal)) => {
                let reply = self.0.host.request(Request::get("/status", STATUS_TIMEOUT, signal));
                let this = self.clone();
                async move {
                    let reply = reply.await;
                    this.finish_read(id, &token, reply)
                }
                .boxed_local()
            }
            None => futures::future::ready(false).boxed_local(),
        };
        let read = Read { id, done: done.shared() };
        self.0.inner.borrow_mut().latest = Some(read.clone());
        self.0.host.spawn(read.done.clone().map(drop).boxed_local());
        read
    }

    fn finish_read(&self, id: u64, token: &Token, reply: crate::io::Reply) -> bool {
        let latest = |inner: &Inner| inner.reading.as_ref().is_some_and(|(reading, _)| *reading == id);
        if !latest(&self.0.inner.borrow()) {
            return false;
        }
        let accepted = reply.ok().filter(|r| r.ok()).and_then(|r| {
            let body = r.json().filter(Value::is_object)?;
            Some((body, read_version(&r)))
        });
        let applied = self.update(|inner, now| {
            let Some((body, version)) = accepted else {
                inner.view.retries = inner.view.retries.saturating_add(1);
                let last = inner.get(now);
                inner.view.snapshot = Snapshot {
                    phase: Phase::Confirming,
                    target: None,
                    can_seek: Some(false),
                    dac: None,
                    ..last
                };
                inner.view.effects.push(Effect::Notify);
                return false;
            };
            let fresh = inner
                .with_feed(now, |feed, page| feed.accept_snapshot(token, version.as_ref(), true, now, page));
            if !fresh {
                if inner.feed.needs_status() {
                    inner.view.retries = inner.view.retries.saturating_add(1);
                }
                return false;
            }
            inner.with_feed(now, |feed, page| feed.observe_status(token, version.as_ref(), &body, now, page));
            let previous = inner.view.held.clone().unwrap_or_else(|| inner.get(now));
            inner.view.publish(&body, version, previous, now);
            true
        });
        let mut inner = self.0.inner.borrow_mut();
        if latest(&inner) {
            inner.reading = None;
        }
        applied
    }

    fn tick(&self) {
        let (poll, reading) = self.update(|inner, now| {
            let poll = inner.with_feed(now, |feed, page| feed.should_poll(now, page));
            (poll, inner.reading.is_some())
        });
        if reading {
            return;
        }
        let read = self.update(|inner, now| {
            let value = inner.get(now);
            let tail = value.duration.is_some_and(|d| d > 0.0 && value.position.unwrap_or(0.0) >= d);
            let retries = inner.view.retries;
            if poll
                || (retries > 0 && retries < 3)
                || (tail && inner.feed.should_confirm_tail(value.track_id.as_deref(), now))
            {
                return true;
            }
            // A quiet track commit can precede the first completed transfer.
            let unproven = value.output.as_ref().is_some_and(|o| o.completed_frames.unwrap_or(0) == 0);
            if !inner.view.resuming
                && retries == 0
                && !tail
                && value.phase == Phase::Confirming
                && unproven
                && inner.view.confirmations < 3
            {
                inner.view.confirmations += 1;
                return true;
            }
            if inner.view.snapshot.phase == Phase::Playing {
                inner.view.effects.push(Effect::Notify);
            }
            false
        });
        if read {
            drop(self.read_status());
        }
    }

    pub fn start(&self) {
        self.0.inner.borrow_mut().started = true;
        self.sync();
    }

    pub fn stop(&self) {
        self.0.inner.borrow_mut().started = false;
        self.sync();
    }

    pub fn set_visible(&self, visible: bool) {
        self.0.inner.borrow_mut().visible = visible;
        self.sync();
    }

    fn sync(&self) {
        let (active, running) = {
            let inner = self.0.inner.borrow();
            (inner.active(), inner.timer.is_some())
        };
        if active && !running {
            let shell = Rc::downgrade(&self.0);
            let tick = move || {
                if let Some(shell) = shell.upgrade() {
                    Playback(shell).tick();
                }
            };
            let timer = self.0.host.timer(1000, true, Rc::new(tick));
            let resumed = self.update(|inner, now| {
                inner.feed.start();
                inner.timer = Some(timer);
                inner.view.resuming = true;
                inner.with_feed(now, |feed, page| feed.resume_from_events(now, page))
            });
            if !resumed {
                drop(self.read_status());
            }
        } else if !active && running {
            let timer = self.update(|inner, now| {
                // Keep the clock for a matching ready, but freeze the visible position
                // while the feed checks this playback again.
                if !inner.view.resuming {
                    inner.view.held = Some(inner.view.projected(now));
                }
                inner.lifecycle += 1;
                cancel(&mut inner.reading);
                inner.with_feed(now, |feed, page| feed.stop(page));
                inner.timer.take()
            });
            drop(timer);
        }
    }

    fn same_page(&self, lifecycle: u64) -> bool {
        let inner = self.0.inner.borrow();
        inner.active() && inner.lifecycle == lifecycle
    }

    async fn recover<T>(&self, error: IntentError, lifecycle: u64) -> Result<T, IntentError> {
        if self.same_page(lifecycle) {
            self.0.inner.borrow_mut().feed.allow_reconnect();
            self.refresh().await;
        }
        Err(error)
    }

    /// Follow the read a command started, or the one that replaced it, without sending
    /// anything again. Only a status at least as new as the reply can confirm it.
    async fn read_back(
        &self,
        lifecycle: u64,
        version: Option<&Version>,
        matches: impl Fn(&Snapshot) -> bool,
        stale: bool,
    ) -> bool {
        let covered = || {
            let inner = self.0.inner.borrow();
            inner.active()
                && !inner.view.resuming
                && inner.lifecycle == lifecycle
                && inner.view.snapshot.version.as_ref().is_some_and(|now| {
                    version.is_none_or(|v| v.epoch == now.epoch && now.seq >= v.seq && now.seek >= v.seek)
                })
        };
        let confirmed = || matches(&self.0.inner.borrow().view.snapshot);
        if stale && covered() && confirmed() {
            return true;
        }
        let running = {
            let inner = self.0.inner.borrow();
            inner.latest.clone().filter(|_| stale && inner.reading.is_some())
        };
        let mut read = running.unwrap_or_else(|| self.read_status());
        for round in 0..3 {
            let applied = read.done.clone().await;
            if !self.same_page(lifecycle) {
                return false;
            }
            let latest = self.0.inner.borrow().latest.clone();
            if let Some(newer) = latest.filter(|latest| latest.id != read.id) {
                read = newer;
                continue;
            }
            if !covered() {
                return false;
            }
            // A track commit can also cancel the read without starting another.
            if applied && round == 0 && !stale {
                return true;
            }
            let newer = version.is_some_and(|v| {
                self.0.inner.borrow().view.snapshot.version.as_ref().is_some_and(|now| now.seq > v.seq)
            });
            return (applied || newer) && confirmed();
        }
        false
    }

    /// Send one command for the playback the listener saw. An error means the page must
    /// not claim success. The command is never sent again.
    pub async fn send(&self, action: Action, target: &str) -> Result<Reply, IntentError> {
        let lifecycle = self.0.inner.borrow().lifecycle;
        if !self.0.inner.borrow().current(target) {
            return self.recover(IntentError::Conflict, lifecycle).await;
        }
        if let Action::Seek(position) = action {
            let now = self.get();
            let inside = position >= 0.0 && now.duration.is_some_and(|end| position <= end);
            if now.can_seek != Some(true) || !inside {
                return Err(IntentError::Unconfirmed);
            }
        }
        let (token, pending) = {
            let mut inner = self.0.inner.borrow_mut();
            (inner.feed.begin_request(), inner.view.snapshot.pending_target.clone())
        };
        let pending = if matches!(action, Action::Seek(_)) { PendingTarget::Unsupported } else { pending };
        let reply = match conditional(&*self.0.host, action, target, &pending).await {
            Ok(reply) => reply,
            Err(error) => return self.recover(failure(error.conflict), lifecycle).await,
        };
        let answered = reply.body["playback_target"].as_str();
        let accepted_target = reply.body["accepted_target"].as_str().filter(|t| !t.is_empty());
        let accepted = accepted_target.is_some() && accepted_target == answered;
        let navigation = action.navigates();
        let reload = matches!(action, Action::Resume | Action::Seek(_))
            && reply.body["tidal_memory_preparing"] == true;
        let same_epoch = {
            let inner = self.0.inner.borrow();
            inner.view.snapshot.version.as_ref().is_some_and(|v| v.epoch == reply.version.epoch)
        };
        if reply.body["ok"] != true
            || (accepted_target.is_some() && !accepted)
            || (reload && (!accepted || answered == Some(target)))
            || (!navigation && !reload && answered != Some(target))
            || !same_epoch
        {
            return self.recover(failure(reply.conflict), lifecycle).await;
        }
        let stale = !self.update(|inner, now| {
            inner.with_feed(now, |feed, page| {
                feed.accept_snapshot(&token, Some(&reply.version), false, now, page)
            })
        });
        if stale {
            let shown = accepted_target.filter(|_| navigation && accepted).is_some_and(|accepted| {
                self.0.inner.borrow().feed.confirmed_navigation(&token, &reply.version, accepted)
            });
            if shown {
                return Ok(reply);
            }
            if navigation || reload {
                return self.recover(IntentError::Unconfirmed, lifecycle).await;
            }
        }
        // A command's reply is partial and cannot prove what is actually playing.
        self.0.inner.borrow_mut().feed.allow_reconnect();
        let matches = |s: &Snapshot| {
            if navigation || reload {
                return accepted && s.target.as_deref() == accepted_target;
            }
            if s.target.as_deref() != Some(target)
                || s.version.as_ref().map(|v| v.seek) != Some(reply.version.seek)
            {
                return false;
            }
            match (action, &s.pending) {
                (Action::Seek(_), _) => true,
                (_, Some(pending)) => pending.autoplay == Some(action == Action::Resume),
                (Action::Pause, None) => s.phase == Phase::Paused,
                (_, None) => s.phase == Phase::Playing,
            }
        };
        let confirmed = self.read_back(lifecycle, Some(&reply.version), matches, stale).await;
        let inner = self.0.inner.borrow();
        let now = &inner.view.snapshot;
        if !confirmed || (stale && !matches(now)) || (reload && now.target.as_deref() != accepted_target) {
            return Err(IntentError::Unconfirmed);
        }
        drop(inner);
        Ok(reply)
    }

    pub async fn toggle_mode(&self, mode: Mode) -> Result<Value, IntentError> {
        let lifecycle = self.0.inner.borrow().lifecycle;
        let current = {
            let inner = self.0.inner.borrow();
            inner.view.snapshot.target.as_deref().is_some_and(|target| inner.current(target))
        };
        if !current {
            return self.recover(IntentError::Conflict, lifecycle).await;
        }
        let token = self.0.inner.borrow_mut().feed.begin_request();
        let url = match mode {
            Mode::Repeat => "/tidal/repeat",
            Mode::Shuffle => "/tidal/shuffle",
        };
        let request = Request::get(url, STATUS_TIMEOUT, AbortSignal::default());
        let reply = self.0.host.request(request).await.ok().filter(|r| r.ok());
        let Some((body, version)) = reply.and_then(|r| Some((r.json()?, read_version(&r)))) else {
            return self.recover(IntentError::Unconfirmed, lifecycle).await;
        };
        if self.0.inner.borrow().lifecycle != lifecycle {
            return Err(IntentError::Unconfirmed);
        }
        let (repeat, shuffle) = (Repeat::read(&body["repeat"]), body["shuffle"].as_bool());
        let matches = |s: &Snapshot| match mode {
            Mode::Repeat => s.repeat == repeat,
            Mode::Shuffle => s.shuffle == shuffle,
        };
        let mut stale = false;
        match mode {
            Mode::Repeat => {
                let known = |v: &&Version| {
                    self.0
                        .inner
                        .borrow()
                        .view
                        .snapshot
                        .version
                        .as_ref()
                        .is_some_and(|now| now.epoch == v.epoch)
                };
                let Some((version, repeat)) = version.as_ref().filter(known).zip(repeat) else {
                    return self.recover(IntentError::Unconfirmed, lifecycle).await;
                };
                let ack = self.update(|inner, now| {
                    inner.view.cursor =
                        Some(Cursor { ready: false, epoch: version.epoch.clone(), seq: version.seq });
                    let ack = inner
                        .with_feed(now, |feed, page| feed.accept_repeat(&token, version, repeat, now, page));
                    inner.view.cursor = None;
                    ack
                });
                stale = ack == Ack::Stale;
                if ack == Ack::Applied && matches(&self.0.inner.borrow().view.snapshot) {
                    return Ok(body);
                }
            }
            Mode::Shuffle if shuffle.is_none() => {
                return self.recover(IntentError::Unconfirmed, lifecycle).await;
            }
            Mode::Shuffle => (self.0.on_queue)(None),
        }
        let confirmed = self.read_back(lifecycle, version.as_ref(), matches, stale).await;
        if confirmed && matches(&self.0.inner.borrow().view.snapshot) {
            Ok(body)
        } else {
            Err(IntentError::Unconfirmed)
        }
    }
}

fn failure(conflict: bool) -> IntentError {
    if conflict {
        IntentError::Conflict
    } else {
        IntentError::Unconfirmed
    }
}
