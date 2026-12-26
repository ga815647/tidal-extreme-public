//! Catalog reads through the player's own TIDAL login, shared and kept briefly.
//! The page never holds a member token. It only knows an opaque account marker.

use crate::catalog::{numeric_id, valid_artist_rows, word_id, CatalogError};
use crate::io::{AbortHandle, AbortSignal, Host, Request};
use crate::json::{parse, truthy};
use futures::future::{FutureExt, LocalBoxFuture, Shared};
use serde_json::Value;
use std::cell::{Cell, RefCell};
use std::rc::Rc;

/// Bounds the serialized replies, not the memory they take once parsed.
const MAX_UNITS: usize = 1024 * 1024;
const MAX_ENTRIES: usize = 24;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Feature {
    Search,
    Home,
    Collection,
    Artist,
    AlbumTracks,
    PlaylistTracks,
    MixTracks,
    TrackRadio,
    ArtistRadio,
    Categories,
    Category,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Shelf {
    Songs,
    Albums,
    Artists,
    Playlists,
}

impl Shelf {
    pub const ALL: [Self; 4] = [Self::Songs, Self::Albums, Self::Artists, Self::Playlists];

    pub fn wire(self) -> &'static str {
        match self {
            Self::Songs => "mysongs",
            Self::Albums => "myalbums",
            Self::Artists => "myartists",
            Self::Playlists => "myplaylists",
        }
    }
}

impl Feature {
    fn radio(self) -> bool {
        matches!(self, Self::Home | Self::TrackRadio | Self::ArtistRadio | Self::MixTracks)
    }

    /// Only these exact paths may be asked of the player.
    fn allows(self, url: &str) -> bool {
        let Some(path) = url.strip_prefix("/tidal/") else { return false };
        let after = |prefix: &str| path.strip_prefix(prefix);
        let numeric = |id: Option<&str>| id.is_some_and(|id| numeric_id(&Value::from(id)));
        let word = |id: Option<&str>| id.is_some_and(word_id);
        match self {
            Self::Search => after("search?q=")
                .and_then(|q| q.strip_suffix("&limit=30"))
                .is_some_and(|q| !q.is_empty() && !q.contains(['&', '#', '?'])),
            Self::Home => path == "home?wait=1&view=radio",
            Self::Collection => Shelf::ALL.iter().any(|shelf| after(shelf.wire()) == Some("?wait=1")),
            Self::Artist => numeric(after("artist/").map(|id| id.strip_suffix("/albums").unwrap_or(id))),
            Self::AlbumTracks => numeric(after("album/")),
            Self::PlaylistTracks => word(after("playlist/")),
            Self::MixTracks => word(after("mix/")),
            Self::TrackRadio => numeric(after("radio/track/")),
            Self::ArtistRadio => numeric(after("radio/artist/")),
            Self::Categories => matches!(path, "explore/categories" | "explore/categories?refresh=1"),
            Self::Category => after("explore/category?id=").is_some_and(|rest| {
                let (id, section) =
                    rest.split_once("&section=").map_or((rest, None), |(id, s)| (id, Some(s)));
                word_id(id) && section.is_none_or(section_id)
            }),
        }
    }

    fn lifetime(self) -> f64 {
        match self {
            Self::Search => 60_000.0,
            Self::Home => 120_000.0,
            _ => 300_000.0,
        }
    }
}

/// `/^[a-f0-9]{32}$/`
pub fn section_id(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
}

fn valid_rows(rows: &Value) -> bool {
    let tidal = |row: &Value| {
        (row.is_object() || row.is_array()) && row.get("source").is_none_or(|source| source == "tidal")
    };
    rows.as_array().is_some_and(|rows| rows.iter().all(tidal))
}

fn cacheable(feature: Feature, data: &Value, path: &str) -> bool {
    let foreign = truthy(&data["source"]) && data["source"] != "tidal";
    if !truthy(data) || truthy(&data["error"]) || data["ok"] == false || data["complete"] == false || foreign
    {
        return false;
    }
    match feature {
        Feature::Categories => valid_rows(&data["categories"]),
        Feature::Category => truthy(&data["category"]) && valid_rows(&data["items"]),
        Feature::Search => valid_rows(&data["tracks"]) && data.get("playlists").is_none_or(valid_rows),
        Feature::Artist => valid_artist_rows(data, path.ends_with("/albums")),
        Feature::Home => valid_rows(data),
        _ => valid_rows(if data.is_array() { data } else { &data["tracks"] }),
    }
}

type Outcome = Result<Rc<Value>, CatalogError>;

/// One request, and how many readers still want its reply.
struct Job {
    id: u64,
    control: AbortHandle,
    readers: Cell<usize>,
    result: RefCell<Option<Shared<LocalBoxFuture<'static, Outcome>>>>,
}

struct Entry {
    key: String,
    data: Rc<Value>,
    size: usize,
    until: f64,
}

#[derive(Default)]
struct State {
    pending: Vec<(String, Rc<Job>)>,
    /// Least recently used first.
    recent: Vec<Entry>,
    owner: Option<String>,
    radio: bool,
    jobs: u64,
}

struct Shell {
    host: Rc<dyn Host>,
    on_invalid: Rc<dyn Fn()>,
    state: RefCell<State>,
}

#[derive(Clone)]
pub struct NucCatalog(Rc<Shell>);

impl State {
    fn take(&mut self, key: &str) -> Option<Entry> {
        let at = self.recent.iter().position(|entry| entry.key == key)?;
        Some(self.recent.remove(at))
    }

    fn keep(&mut self, entry: Entry) {
        if entry.size > MAX_UNITS {
            return;
        }
        self.take(&entry.key);
        let mut units: usize = self.recent.iter().map(|e| e.size).sum();
        while self.recent.len() >= MAX_ENTRIES || units + entry.size > MAX_UNITS {
            units -= self.recent.remove(0).size;
        }
        self.recent.push(entry);
    }

    fn job(&self, key: &str) -> Option<&Rc<Job>> {
        self.pending.iter().find(|(pending, _)| pending == key).map(|(_, job)| job)
    }

    fn finish(&mut self, key: &str, id: u64) -> Option<Rc<Job>> {
        let at = self.pending.iter().position(|(pending, job)| pending == key && job.id == id)?;
        Some(self.pending.remove(at).1)
    }
}

/// Stops the request once nobody waits for it.
struct Reader {
    shell: Rc<Shell>,
    key: String,
    job: Rc<Job>,
}

impl Drop for Reader {
    fn drop(&mut self) {
        self.job.readers.set(self.job.readers.get() - 1);
        if self.job.readers.get() == 0 {
            let unused = self.shell.state.borrow_mut().finish(&self.key, self.job.id);
            if let Some(job) = unused {
                job.control.abort();
            }
        }
    }
}

impl NucCatalog {
    /// `on_invalid` hears that a reply belonged to another account.
    pub fn new(host: Rc<dyn Host>, on_invalid: Rc<dyn Fn()>) -> Self {
        Self(Rc::new(Shell { host, on_invalid, state: RefCell::default() }))
    }

    pub fn account(&self) -> Option<String> {
        self.0.state.borrow().owner.clone()
    }

    pub fn radio_visible(&self) -> bool {
        self.0.state.borrow().radio
    }

    /// Follow the login in an accepted status. True if pages of the last one must go.
    pub fn observe(&self, body: &Value) -> bool {
        // An older host's track change says someone is logged in, but not who.
        if body["logged_in"] != false && body.get("tidal_library_account").is_none() {
            return false;
        }
        let marker = body["tidal_library_account"].as_str().filter(|m| section_id(m));
        let next = marker.filter(|_| body["logged_in"] == true).map(str::to_owned);
        let jobs = {
            let mut state = self.0.state.borrow_mut();
            let shown = match &body["show_tidal_radio"] {
                Value::Null => next != state.owner || state.radio,
                shown => *shown == true,
            };
            let radio = next.is_some() && shown;
            if next == state.owner && radio == state.radio {
                return false;
            }
            state.recent.clear();
            state.owner = next;
            state.radio = radio;
            std::mem::take(&mut state.pending)
        };
        for (_, job) in jobs {
            job.control.abort();
        }
        true
    }

    pub fn dispose(&self) {
        self.observe(&serde_json::json!({"logged_in": false}));
    }

    async fn load(
        self,
        id: u64,
        feature: Feature,
        path: String,
        key: String,
        account: String,
        reply: crate::io::Reply,
    ) -> Outcome {
        let current = {
            let state = self.0.state.borrow();
            state.owner.as_ref() == Some(&account) && state.job(&key).is_some_and(|job| job.id == id)
        };
        if !current {
            return Err(CatalogError::Aborted);
        }
        let result = (|| {
            let reply = reply.map_err(|_| CatalogError::Unavailable)?;
            let marker = reply.header("X-Tidal-Library-Account");
            if reply.invalidates_catalog(&account) {
                self.dispose();
                (self.0.on_invalid)();
                return Err(CatalogError::Aborted);
            }
            if !reply.ok() {
                return Err(CatalogError::Status(reply.status));
            }
            let marked = marker.is_some();
            let data = parse(&reply.text).map_err(|_| CatalogError::Unavailable)?;
            if (feature == Feature::Collection && !marked) || !cacheable(feature, &data, &path) {
                return Err(CatalogError::Unavailable);
            }
            let data = Rc::new(data);
            // Older players do not mark every reply. An unmarked one serves this read only.
            if marked {
                self.0.state.borrow_mut().keep(Entry {
                    key: key.clone(),
                    data: data.clone(),
                    size: reply.text.encode_utf16().count(),
                    until: self.0.host.wall_clock() + feature.lifetime(),
                });
            }
            Ok(data)
        })();
        let done = self.0.state.borrow_mut().finish(&key, id);
        drop(done);
        result
    }

    /// Read one allowed path for the current account. Equal reads share a request.
    pub async fn fetch(&self, feature: Feature, url: &str, timeout_ms: u32, signal: &AbortSignal) -> Outcome {
        let Some(account) = self.account().filter(|_| !signal.aborted()) else {
            return Err(CatalogError::Aborted);
        };
        if !feature.allows(url) || (feature.radio() && !self.radio_visible()) {
            return Err(CatalogError::Unavailable);
        }
        let path = match feature {
            Feature::Search => format!("{url}&view=tracks_playlists"),
            _ => url.to_owned(),
        };
        let refresh = feature == Feature::Categories && url.ends_with("?refresh=1");
        let key = path.trim_end_matches("?refresh=1").to_owned();
        let kept = self.0.state.borrow_mut().take(&key);
        if let Some(entry) = kept.filter(|e| !refresh && self.0.host.wall_clock() < e.until) {
            let data = entry.data.clone();
            self.0.state.borrow_mut().recent.push(entry);
            return Ok(data);
        }
        let running = self.0.state.borrow().job(&key).cloned();
        let job = running.unwrap_or_else(|| {
            let job = {
                let mut state = self.0.state.borrow_mut();
                state.jobs += 1;
                let id = state.jobs;
                let job = Rc::new(Job {
                    id,
                    control: AbortHandle::new(),
                    readers: Cell::new(0),
                    result: RefCell::default(),
                });
                state.pending.push((key.clone(), job.clone()));
                job
            };
            let mut request = Request::get(path.clone(), timeout_ms, job.control.signal());
            request.catalog_account = Some(account.clone());
            let reply = self.0.host.request(request);
            let (this, id, key) = (self.clone(), job.id, key.clone());
            let work = async move {
                let reply = reply.await;
                this.load(id, feature, path, key, account, reply).await
            };
            *job.result.borrow_mut() = Some(work.boxed_local().shared());
            job
        });
        job.readers.set(job.readers.get() + 1);
        let _reader = Reader { shell: self.0.clone(), key, job: job.clone() };
        let result = job.result.borrow().clone();
        match result {
            Some(result) => signal.guard(result).await.unwrap_or(Err(CatalogError::Aborted)),
            None => Err(CatalogError::Aborted),
        }
    }

    fn discard(&self, key: &str) {
        let job = {
            let mut state = self.0.state.borrow_mut();
            state.take(key);
            let id = state.job(key).map(|job| job.id);
            id.and_then(|id| state.finish(key, id))
        };
        if let Some(job) = job {
            job.control.abort();
        }
    }

    /// Forget what a change of the collection made wrong. An older host does not name
    /// the deleted playlist's catalog ID, so every search and list goes.
    pub fn invalidate(&self, shelf: Shelf, deleted: Option<&str>) {
        self.discard(&format!("/tidal/{}?wait=1", shelf.wire()));
        if shelf != Shelf::Playlists {
            return;
        }
        let wrong: Vec<String> = {
            let state = self.0.state.borrow();
            let pending = state.pending.iter().map(|(key, _)| (key, None));
            let recent = state.recent.iter().map(|entry| (&entry.key, Some(&entry.data)));
            pending
                .chain(recent)
                .filter(|(key, data)| {
                    if key.starts_with("/tidal/search?") {
                        // A pending search can still return the deleted playlist.
                        let rows = data.and_then(|data| data["playlists"].as_array());
                        deleted.zip(rows).is_none_or(|(id, rows)| rows.iter().any(|row| row["id"] == id))
                    } else {
                        key.strip_prefix("/tidal/playlist/").is_some_and(|id| deleted.is_none_or(|d| d == id))
                    }
                })
                .map(|(key, _)| key.clone())
                .collect()
        };
        for key in wrong {
            self.discard(&key);
        }
    }
}
