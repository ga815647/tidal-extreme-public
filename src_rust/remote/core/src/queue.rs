//! The playing queue. Every edit names the queue the listener saw, and is sent once.

use crate::contract::{IntentError, PendingTarget, Phase, Snapshot};
use crate::io::{AbortHandle, AbortSignal, Body, Host, Method, Request, Response};
use crate::json::{safe_int, trim, truthy, LONE_SURROGATE};
use crate::listen::{Listeners, Subscription};
use futures::future::{FutureExt, LocalBoxFuture};
use serde_json::{json, Map, Value};
use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;

const PATH: &str = "/tidal/queue";
const TIMEOUT: u32 = 7000;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ContextKind {
    Track,
    Mix,
    TrackRadio,
    ArtistRadio,
    Artist,
    Album,
    Playlist,
    MySongs,
}

impl ContextKind {
    fn wire(self) -> &'static str {
        match self {
            Self::Track => "track",
            Self::Mix => "mix",
            Self::TrackRadio => "tidal_radio_track",
            Self::ArtistRadio => "tidal_radio_artist",
            Self::Artist => "artist",
            Self::Album => "album",
            Self::Playlist => "playlist",
            Self::MySongs => "mysongs",
        }
    }
}

/// Where the listener started playing from.
#[derive(Clone, Debug)]
pub struct Context {
    pub kind: ContextKind,
    pub id: String,
    pub title: String,
}

/// The selection and queue an open menu belongs to.
#[derive(Clone, Debug)]
pub struct Edit {
    pub target: String,
    pub cursor: u64,
    pub version: String,
}

impl Edit {
    pub fn of(snapshot: &Snapshot) -> Option<Self> {
        Some(Self {
            target: snapshot.target.clone()?,
            cursor: snapshot.queue_index?,
            version: snapshot.queue_version.clone()?,
        })
    }
}

#[derive(Clone, Debug)]
pub enum Intent {
    Single { track: Value, context: Context },
    Collection { tracks: Vec<Value>, index: usize, context: Context },
    Jump { index: usize, cursor: u64, version: String },
    Append { tracks: Vec<Value>, at: Edit },
    InsertNext { tracks: Vec<Value>, at: Edit },
    MoveEnd { index: usize, at: Edit },
    MoveNext { index: usize, at: Edit },
}

#[derive(Debug)]
pub struct Preview {
    pub tracks: Vec<Value>,
    pub cursor: usize,
}

#[derive(Debug)]
pub struct QueueSnapshot {
    /// Display only. All request guards still refer to the committed cursor and version.
    pub preview: Option<Preview>,
    pub tracks: Vec<Value>,
    pub cursor: usize,
    pub version: String,
}

/// `/^[1-9]\d*$/` on a string or an exact integer.
fn valid_id(id: &Value) -> bool {
    match id {
        Value::String(s) => !s.starts_with('0') && !s.is_empty() && s.bytes().all(|c| c.is_ascii_digit()),
        _ => safe_int(id).is_some_and(|n| n > 0),
    }
}

fn id_text(id: &Value) -> String {
    id.as_str().map_or_else(|| safe_int(id).unwrap_or(0).to_string(), str::to_owned)
}

fn native(track: &Value) -> bool {
    valid_id(&track["id"]) && track.get("source").is_none_or(|source| source == "tidal")
}

pub fn playable(track: &Value) -> bool {
    native(track)
        && track["playable"] != false
        && track["available"] != false
        && !truthy(&track["unavailable"])
}

/// The host stores details by ID, so repeated songs must agree on whether they can play.
fn check_availability(tracks: &[Value]) -> Result<(), IntentError> {
    let mut known = HashMap::new();
    for track in tracks.iter().filter(|t| native(t)) {
        let available = playable(track);
        if *known.entry(id_text(&track["id"])).or_insert(available) != available {
            return Err(IntentError::Unconfirmed);
        }
    }
    Ok(())
}

/// Fold line breaks in credits, and drop only text the host's queue would refuse.
pub fn display(value: &Value) -> String {
    let Some(raw) = value.as_str() else { return String::new() };
    let blank = |c: char| c == ' ' || c == '\t';
    let mut line = String::with_capacity(raw.len());
    let mut rest = raw;
    while let Some(c) = rest.chars().next() {
        let after = rest.trim_start_matches(blank);
        let run = &rest[..rest.len() - after.len()];
        let controls = after.trim_start_matches(|c: char| c.is_ascii_control());
        if controls.len() < after.len() {
            line.push(' ');
            rest = controls.trim_start_matches(blank);
        } else if !run.is_empty() {
            line.push_str(if run.contains('\t') { " " } else { run });
            rest = after;
        } else {
            line.push(c);
            rest = &rest[c.len_utf8()..];
        }
    }
    let line = trim(&line);
    let markup = line.match_indices('<').any(|(at, _)| {
        line[at + 1..].starts_with(|c: char| c.is_ascii_alphabetic() || matches!(c, '!' | '/' | '?'))
    });
    let refused = markup || line.contains("://") || line.contains(LONE_SURROGATE);
    if refused || (line.len() > 2048 && line.chars().count() > 2048) {
        return String::new();
    }
    line.to_owned()
}

fn first_text(track: &Value, keys: [&str; 2]) -> String {
    let texts = keys.map(|key| display(&track[key]));
    texts.into_iter().find(|t| !t.is_empty()).unwrap_or_default()
}

/// The track's cover if TIDAL serves it, else nothing.
pub fn artwork(track: &Value) -> &str {
    let url = ["cover", "image_url"].iter().filter_map(|key| track[*key].as_str()).find(|u| !u.is_empty());
    let trusted = |url: &str| {
        let path = url.strip_prefix("https://resources.tidal.com/images/")?;
        let (name, kind) = path.rsplit_once('.')?;
        let word = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'/' | b'-');
        (matches!(kind, "png" | "jpg" | "jpeg" | "webp") && !name.is_empty() && name.bytes().all(word))
            .then_some(())
    };
    url.filter(|url| trusted(url).is_some()).unwrap_or_default()
}

fn track_rows(tracks: &[Value], single: bool) -> Result<Vec<Value>, IntentError> {
    // Unavailable entries stay in place, so every later song keeps its position.
    check_availability(tracks)?;
    let row = |(index, track): (usize, &Value)| {
        let moved = track.get("originalIndex").is_some_and(|at| safe_int(at) != Some(index as u64));
        if !native(track) || (!single && moved) {
            return Err(IntentError::Unconfirmed);
        }
        let mut row = Map::new();
        row.insert("id".into(), track["id"].clone());
        row.insert("source".into(), "tidal".into());
        row.insert("title".into(), first_text(track, ["title", "name"]).into());
        row.insert("artist".into(), first_text(track, ["artist", "sub_title"]).into());
        for (key, other) in [("album_id", "albumId"), ("artist_id", "artistId")] {
            let id = if track[key].is_null() { &track[other] } else { &track[key] };
            if valid_id(id) && id_text(id).len() <= 19 {
                row.insert(key.into(), id.clone());
            }
        }
        row.insert("cover".into(), artwork(track).into());
        let duration = &track["duration"];
        let known = duration.as_f64().is_some_and(|d| d.is_finite() && d > 0.0);
        row.insert("duration".into(), if known { duration.clone() } else { json!(0) });
        row.insert("quality".into(), display(&track["quality"]).into());
        if !playable(track) {
            row.insert("playable".into(), false.into());
        }
        Ok(Value::Object(row))
    };
    tracks.iter().enumerate().map(row).collect()
}

fn replacement(
    tracks: &[Value],
    index: usize,
    context: &Context,
    single: bool,
) -> Result<Value, IntentError> {
    let word = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    let id = &context.id;
    let valid = tracks.get(index).is_some_and(playable)
        && single == (context.kind == ContextKind::Track)
        && (!single || (tracks.len() == 1 && id_text(&tracks[0]["id"]) == *id))
        && !id.is_empty()
        && id.bytes().all(word);
    if !valid {
        return Err(IntentError::Unconfirmed);
    }
    Ok(json!({"tracks": track_rows(tracks, single)?, "start_index": index, "context_id": id,
        "context_title": display(&json!(context.title)), "context_type": context.kind.wire()}))
}

fn valid_version(v: &Value) -> Option<&str> {
    v.as_str().filter(|s| !s.is_empty() && s.bytes().all(|c| c.is_ascii_graphic()))
}

fn snapshot(mut body: Value, live: Option<&Snapshot>) -> Result<QueueSnapshot, IntentError> {
    let Some(Value::Array(tracks)) = body.get_mut("tracks").map(Value::take) else {
        return Err(IntentError::Unconfirmed);
    };
    let cursor = safe_int(&body["queue_index"]).filter(|&i| i < tracks.len().max(1) as u64);
    let complete = body.get("queue_length").is_none_or(|n| safe_int(n) == Some(tracks.len() as u64));
    let (Some(cursor), Some(version), true) = (cursor, valid_version(&body["queue_version"]), complete)
    else {
        return Err(IntentError::Unconfirmed);
    };
    check_availability(&tracks)?;
    let version = version.to_owned();
    let preview = if body["pending_queue"].is_null() {
        None
    } else {
        let error = || IntentError::Unconfirmed;
        let live = live.ok_or_else(error)?;
        let pending = live.pending.as_ref().ok_or_else(error)?;
        let staged = &mut body["pending_queue"];
        let index = safe_int(&staged["queue_index"]).ok_or_else(error)?;
        let Some(Value::Array(rows)) = staged.get_mut("tracks").map(Value::take) else {
            return Err(error());
        };
        if !matches!(&live.pending_target, PendingTarget::Target(target) if staged["target"] == *target)
            || pending.index != Some(index)
            || index >= rows.len() as u64
            || safe_int(&staged["queue_length"]) != Some(rows.len() as u64)
            || id_text(&rows[index as usize]["id"]) != pending.track_id
            || pending.occurrence.is_some_and(|n| safe_int(&rows[index as usize]["occurrence"]) != Some(n))
        {
            return Err(error());
        }
        check_availability(&rows)?;
        Some(Preview { tracks: rows, cursor: index as usize })
    };
    Ok(QueueSnapshot { cursor: cursor as usize, version, tracks, preview })
}

/// The last position an edit may not touch. Everything up to a pending song is fixed.
pub fn protected_through(s: &Snapshot) -> u64 {
    let playing = s.queue_index.unwrap_or(0);
    s.pending.as_ref().map_or(playing, |p| p.index.unwrap_or(u64::MAX).max(playing))
}

fn read_reply(reply: Response, edit: bool) -> Result<Value, IntentError> {
    match reply.status {
        409 => return Err(IntentError::Conflict),
        400 => return Err(IntentError::InvalidQueue),
        _ => {}
    }
    let body = reply.json().ok_or(IntentError::Unconfirmed)?;
    if truthy(&body["queue_changed"]) {
        return Err(IntentError::Conflict);
    }
    let accepted = reply.ok()
        && (!edit || reply.status == 200)
        && truthy(&body)
        && !truthy(&body["error"])
        && !truthy(&body["offline"])
        && body["ok"] != false;
    accepted.then_some(body).ok_or(IntentError::Unconfirmed)
}

type Shown = Option<Rc<QueueSnapshot>>;

#[derive(Default)]
struct State {
    current: Shown,
    reading: Option<AbortHandle>,
    disposed: bool,
    editing: bool,
}

struct Shell {
    host: Rc<dyn Host>,
    foreground: Rc<dyn Fn() -> Option<Snapshot>>,
    on_change: Rc<dyn Fn() -> LocalBoxFuture<'static, ()>>,
    state: RefCell<State>,
    views: Listeners<Shown>,
}

#[derive(Clone)]
pub struct Queue(Rc<Shell>);

/// The foreground an edit's reply must still belong to.
struct Expected {
    target: String,
    cursor: u64,
    version: String,
    length: usize,
}

impl Queue {
    /// `foreground` is the playback state while this page may edit the queue.
    /// `on_change` reads the playback state again after an accepted edit.
    pub fn new(
        host: Rc<dyn Host>,
        foreground: Rc<dyn Fn() -> Option<Snapshot>>,
        on_change: Rc<dyn Fn() -> LocalBoxFuture<'static, ()>>,
    ) -> Self {
        let (state, views) = Default::default();
        Self(Rc::new(Shell { host, foreground, on_change, state, views }))
    }

    pub fn subscribe(&self, view: Rc<dyn Fn(&Shown)>) -> Subscription {
        self.0.views.add(view)
    }

    pub fn dispose(&self) {
        self.0.state.borrow_mut().disposed = true;
        self.invalidate();
        self.0.views.clear();
    }

    fn disposed(&self) -> bool {
        self.0.state.borrow().disposed
    }

    fn invalidate(&self) {
        let reading = {
            let mut state = self.0.state.borrow_mut();
            state.current = None;
            state.reading.take()
        };
        if let Some(reading) = reading {
            reading.abort();
        }
    }

    /// Show the last read again, for example once the playback state is confirmed.
    pub fn redisplay(&self) {
        let current = self.0.state.borrow().current.clone();
        if current.is_some() {
            self.0.views.call(&current);
        }
    }

    /// Read the queue now. None if a later read or another page replaced this one.
    pub fn read(&self) -> LocalBoxFuture<'static, Result<Shown, IntentError>> {
        if self.disposed() {
            return futures::future::ready(Ok(None)).boxed_local();
        }
        self.invalidate();
        let handle = AbortHandle::new();
        let signal = handle.signal();
        self.0.state.borrow_mut().reading = Some(handle);
        let reply = self.0.host.request(Request::get(PATH, TIMEOUT, signal.clone()));
        let this = self.clone();
        async move {
            let result = reply.await.map_err(|_| IntentError::Unconfirmed);
            let result = result
                .and_then(|reply| read_reply(reply, false))
                .and_then(|body| snapshot(body, (this.0.foreground)().as_ref()));
            {
                let mut state = this.0.state.borrow_mut();
                if !state.reading.as_ref().is_some_and(|reading| reading.signal().same(&signal)) {
                    return Ok(None);
                }
                state.reading = None;
                state.current = result.ok().map(Rc::new);
            }
            let current = this.0.state.borrow().current.clone();
            this.0.views.call(&current);
            current.map(Some).ok_or(IntentError::Unconfirmed)
        }
        .boxed_local()
    }

    /// The queue changed on the host. A visible page reads it, any other forgets it.
    pub fn on_queue_change(&self, version: Option<String>) {
        if let Some(read) = self.changed(version.as_deref()) {
            self.0.host.spawn(read.map(drop).boxed_local());
        }
    }

    fn changed(&self, version: Option<&str>) -> Option<LocalBoxFuture<'static, Result<Shown, IntentError>>> {
        let known = {
            let state = self.0.state.borrow();
            let current = state.current.as_ref().map(|c| c.version.as_str());
            state.disposed || version.is_some_and(|v| Some(v) == current)
        };
        if known {
            return None;
        }
        if !self.0.views.is_empty() && !self.0.host.hidden() {
            return Some(self.read());
        }
        self.invalidate();
        None
    }

    fn check_edit(&self, at: &Edit, next: bool, active: &dyn Fn() -> bool) -> Result<Snapshot, IntentError> {
        let live = (self.0.foreground)();
        if self.disposed() || !active() || self.0.host.hidden() {
            return Err(IntentError::Conflict);
        }
        let live = live.ok_or(IntentError::Conflict)?;
        if live.phase == Phase::Idle && live.queue_index.is_none() {
            return Err(IntentError::EmptyQueue);
        }
        if live.pending.is_some() && next {
            return Err(IntentError::PendingQueue);
        }
        let same = live.tidal()
            && !at.version.is_empty()
            && live.target.as_ref() == Some(&at.target)
            && live.queue_version.as_ref() == Some(&at.version)
            && live.queue_index == Some(at.cursor);
        same.then_some(live).ok_or(IntentError::Conflict)
    }

    /// Act on the listener's choice. `active` is false once they have left the page.
    pub async fn act(&self, intent: Intent, active: Rc<dyn Fn() -> bool>) -> Result<Value, IntentError> {
        if self.disposed() {
            return Err(IntentError::Unconfirmed);
        }
        let (action, payload) = match &intent {
            Intent::Append { .. }
            | Intent::InsertNext { .. }
            | Intent::MoveEnd { .. }
            | Intent::MoveNext { .. } => {
                if std::mem::replace(&mut self.0.state.borrow_mut().editing, true) {
                    return Err(IntentError::Conflict);
                }
                let result = self.edit(intent, &*active).await;
                self.0.state.borrow_mut().editing = false;
                return result;
            }
            Intent::Jump { index, cursor, version } => {
                let current = self.0.state.borrow().current.clone();
                if current.as_ref().is_some_and(|c| c.preview.is_some()) {
                    return Err(IntentError::PendingQueue);
                }
                let valid = current.is_some_and(|c| {
                    *version == c.version
                        && *cursor == c.cursor as u64
                        && c.tracks.get(*index).is_some_and(playable)
                });
                if !valid {
                    let _ = self.read().await;
                    return Err(IntentError::Conflict);
                }
                return self.send(&format!("jump/{index}"), None, None).await;
            }
            Intent::Single { track, context } => {
                ("replace", replacement(std::slice::from_ref(track), 0, context, true)?)
            }
            Intent::Collection { tracks, index, context } => {
                ("replace", replacement(tracks, *index, context, false)?)
            }
        };
        self.ensure_read().await?;
        self.send(action, Some(payload), None).await
    }

    /// Have a queue to name in the write. A read replaced meanwhile is not enough.
    async fn ensure_read(&self) -> Result<(), IntentError> {
        if self.0.state.borrow().current.is_some() {
            return Ok(());
        }
        let base = self.read().await?;
        let current = self.0.state.borrow().current.clone();
        match (base, current) {
            (Some(base), Some(current)) if Rc::ptr_eq(&base, &current) => Ok(()),
            _ => Err(IntentError::Conflict),
        }
    }

    async fn edit(&self, intent: Intent, active: &dyn Fn() -> bool) -> Result<Value, IntentError> {
        let (tracks, index, next, at) = match intent {
            Intent::Append { tracks, at } => (Some(tracks), 0, false, at),
            Intent::InsertNext { tracks, at } => (Some(tracks), 0, true, at),
            Intent::MoveEnd { index, at } => (None, index, false, at),
            Intent::MoveNext { index, at } => (None, index, true, at),
            _ => return Err(IntentError::Unconfirmed),
        };
        self.check_edit(&at, next, active)?;
        let mut added = None;
        if let Some(tracks) = &tracks {
            if !tracks.iter().any(playable) {
                return Err(IntentError::InvalidQueue);
            }
            added = Some(track_rows(tracks, tracks.len() == 1)?);
            self.ensure_read().await?;
        }
        let live = self.check_edit(&at, next, active)?;
        let current = self.0.state.borrow().current.clone();
        if current.as_ref().is_some_and(|c| c.preview.is_some()) {
            return Err(IntentError::PendingQueue);
        }
        if current.as_ref().is_some_and(|c| c.tracks.is_empty()) {
            return Err(IntentError::EmptyQueue);
        }
        let same = |c: &Rc<QueueSnapshot>| c.version == at.version && c.cursor as u64 == at.cursor;
        let Some(current) = current.filter(same) else {
            (self.0.on_change)().await;
            return Err(IntentError::Conflict);
        };
        let length = current.tracks.len();
        let expected = |length| Expected {
            target: at.target.clone(),
            cursor: at.cursor,
            version: at.version.clone(),
            length,
        };
        if let Some(rows) = added {
            let length = length + rows.len();
            let action = if next { "insert_next" } else { "append" };
            let payload = json!({"tracks": rows, "expected_queue_version": current.version});
            return self.send(action, Some(payload), Some(expected(length))).await;
        }
        let to = if next { current.cursor + 1 } else { length - 1 };
        let movable = current.tracks.get(index).is_some_and(|track| !next || playable(track));
        if !movable || index as u64 <= protected_through(&live) || index == to {
            return Err(IntentError::Conflict);
        }
        let payload = json!({"from_index": index, "to_index": to, "expected_queue_version": current.version});
        self.send("reorder", Some(payload), Some(expected(length))).await
    }

    /// Whether the foreground still shows this edit's queue, before or after the edit.
    /// Any other target, cursor or version belongs to another operation.
    fn matches(&self, edit: &Expected, version: &str) -> bool {
        (self.0.foreground)().is_some_and(|live| {
            live.tidal()
                && live.target.as_ref() == Some(&edit.target)
                && live.queue_index == Some(edit.cursor)
                && live.queue_version.as_deref().is_some_and(|v| v == edit.version || v == version)
        })
    }

    async fn send(
        &self,
        action: &str,
        payload: Option<Value>,
        edit: Option<Expected>,
    ) -> Result<Value, IntentError> {
        let Some(current) = self.0.state.borrow().current.clone() else { return Err(IntentError::Conflict) };
        let reply = self.0.host.request(Request {
            catalog_account: None,
            method: if payload.is_some() { Method::Post } else { Method::Get },
            url: format!("{PATH}/{action}"),
            headers: vec![
                ("X-Srova-Next-Remote", "1".into()),
                ("X-Srova-Queue-Snapshot", format!("{}:{}", current.cursor, current.version)),
            ],
            body: payload.map_or(Body::Empty, Body::Json),
            timeout_ms: TIMEOUT,
            abort: AbortSignal::default(),
        });
        let reply =
            reply.await.map_err(|_| IntentError::Unconfirmed).and_then(|r| read_reply(r, edit.is_some()));
        let result = reply.and_then(|body| {
            let accepted = match &edit {
                Some(edit) => {
                    let version = valid_version(&body["queue_version"]).filter(|v| *v != edit.version);
                    body["ok"] == true
                        && safe_int(&body["queue_index"]) == Some(edit.cursor)
                        && safe_int(&body["queue_length"]) == Some(edit.length as u64)
                        && body.get("playback_target").is_none_or(|t| *t == edit.target.as_str())
                        && version.is_some_and(|v| self.disposed() || self.matches(edit, v))
                }
                None => body["result"] == "ok" || body["ok"] == true,
            };
            accepted.then_some(body).ok_or(IntentError::Unconfirmed)
        });
        let body = match result {
            Ok(body) => body,
            Err(error) => {
                // Even a timeout can mean the choice was accepted. Read the queue back
                // without ever sending this one again.
                let _ = self.read().await;
                if edit.is_some() && !self.disposed() {
                    (self.0.on_change)().await;
                }
                return Err(error);
            }
        };
        if self.disposed() {
            return Ok(body);
        }
        let Some(edit) = edit else {
            let changed = self.changed(None);
            let read = async {
                if let Some(read) = changed {
                    let _ = read.await;
                }
            };
            futures::future::join(read, (self.0.on_change)()).await;
            return Ok(body);
        };
        // Publishing the new cursor can itself start the visible queue's read.
        (self.0.on_change)().await;
        let version = body["queue_version"].as_str().unwrap_or_default();
        let reading = || self.0.state.borrow().reading.is_some();
        if !self.disposed() && !self.matches(&edit, version) {
            if !reading() {
                let _ = self.read().await;
            }
            return Err(IntentError::Unconfirmed);
        }
        if !reading() {
            if let Some(read) = self.changed(Some(version)) {
                let _ = read.await;
            }
        }
        Ok(body)
    }
}
