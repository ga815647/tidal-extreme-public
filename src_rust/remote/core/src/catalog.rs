//! Turns the player's catalog replies into the rows a page shows.
//!
//! A bad or foreign row rejects its whole reply. Dropping a single row would shift the
//! position of every later song.

use crate::io::AbortSignal;
use crate::json::{safe_int, text, trim, truthy};
use crate::nuc_cache::{section_id, Feature, NucCatalog, Shelf};
use crate::tr_format;
use futures::future::LocalBoxFuture;
use serde_json::{json, Value};
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum CatalogError {
    /// The page, the account or the last reader is gone.
    Aborted,
    Status(u16),
    Unavailable,
    /// The personal library's own reason.
    Code(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Route {
    Now,
    Queue,
    Radio,
    Search,
    Genres,
    Genre { id: String, section: Option<String> },
    Collection { shelf: Shelf },
    Album { id: String },
    Artist { id: String },
    Playlist { id: String, library: bool },
    Mix { id: String },
    TrackRadio { id: String },
    ArtistRadio { id: String },
}

/// The personal library as last read, with what this visit knows about it.
#[derive(Clone, Debug)]
pub struct Image {
    pub body: Rc<Value>,
    pub checked: bool,
    pub reason: Option<String>,
    pub refresh_failed: bool,
    /// A newer check is still running.
    pub checking: bool,
}

impl Image {
    pub fn new(body: Rc<Value>) -> Self {
        let (checked, reason) = (body["checked"] == true, text(&body["reason"]));
        Self { body, checked, reason, refresh_failed: false, checking: false }
    }

    pub fn complete(&self) -> bool {
        self.body["collection_complete"] == true
    }
}

pub trait Shelves {
    /// Whether this player keeps a library of its own.
    fn enabled(&self) -> bool;
    fn snapshot(&self) -> LocalBoxFuture<'static, Result<Image, String>>;
    fn shelf(&self, _shelf: Shelf, _key: Option<String>) -> LocalBoxFuture<'static, Result<Image, String>> {
        self.snapshot()
    }
}

#[derive(Clone, Debug, Default)]
pub struct Page {
    pub items: Vec<Value>,
    pub playlists: Vec<Value>,
    pub sections: Vec<Value>,
    pub title: Option<String>,
    pub artist: Option<String>,
    pub artist_id: Option<String>,
    pub cover: Option<String>,
    /// Radio is turned off for this account.
    pub hidden: bool,
    pub library: Option<Image>,
    pub playlist: Option<Value>,
}

/// A positive integer without a leading zero, as a string or a number.
pub fn numeric_id(id: &Value) -> bool {
    match id {
        Value::String(s) => !s.is_empty() && !s.starts_with('0') && s.bytes().all(|c| c.is_ascii_digit()),
        _ => safe_int(id).is_some_and(|n| n > 0),
    }
}

/// `/^[\w-]+$/`, and not "0".
pub fn word_id(id: &str) -> bool {
    let word = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-');
    !id.is_empty() && id != "0" && id.bytes().all(word)
}

fn path_id(id: &Value) -> bool {
    id.as_str().map_or_else(|| numeric_id(id), word_id)
}

/// The ID of a row as text.
pub fn id_text(id: &Value) -> String {
    id.as_str().map_or_else(|| safe_int(id).map(|n| n.to_string()).unwrap_or_default(), str::to_owned)
}

/// Whether a request stays on the player that served the page.
pub fn is_same_origin_path(url: &str) -> bool {
    let mut chars = url.chars();
    chars.next() == Some('/')
        && !matches!(chars.next(), Some('/' | '\\'))
        && !url.contains(|c: char| c.is_control())
}

pub fn encode_component(s: &str) -> String {
    use std::fmt::Write;
    let mut out = String::with_capacity(s.len());
    for c in s.bytes() {
        if c.is_ascii_alphanumeric() || b"-_.!~*'()".contains(&c) {
            out.push(c as char);
        } else {
            let _ = write!(out, "%{c:02X}");
        }
    }
    out
}

fn foreign(row: &Value) -> bool {
    row.get("source").is_some_and(|source| source != "tidal")
}

/// Checked before caching as well as when shown. A broken row must not become a kept
/// empty discography or move a song.
pub fn valid_artist_rows(rows: &Value, albums: bool) -> bool {
    let valid = |row: &Value| {
        let name = |keys: [&str; 2]| {
            let [first, second] = keys.map(|key| &row[key]);
            if first.is_null() {
                second.clone()
            } else {
                first.clone()
            }
        };
        if !numeric_id(&row["id"])
            || row.get("error").is_some()
            || row["ok"] == false
            || row["complete"] == false
        {
            return false;
        }
        if foreign(row) {
            return false;
        }
        if albums {
            return text(&name(["name", "title"])).is_some();
        }
        let name = name(["title", "name"]);
        let unavailable = row["playable"] == false || row["available"] == false || row["unavailable"] == true;
        name.is_string() || (name.is_null() && unavailable)
    };
    rows.as_array().is_some_and(|rows| rows.iter().all(valid))
}

fn list(rows: &Value) -> Result<&Vec<Value>, CatalogError> {
    rows.as_array().filter(|rows| !rows.iter().any(foreign)).ok_or(CatalogError::Unavailable)
}

fn first_text<'a>(row: &'a Value, keys: &[&str]) -> Option<&'a str> {
    keys.iter().filter_map(|key| row[*key].as_str()).find(|s| !s.is_empty())
}

/// A row to add to. Anything but an object counts as an empty one.
fn object(row: &Value) -> Value {
    if row.is_object() {
        row.clone()
    } else {
        json!({})
    }
}

fn track(row: &Value, index: usize) -> Value {
    let playable = numeric_id(&row["id"])
        && row["playable"] != false
        && row["available"] != false
        && !truthy(&row["unavailable"]);
    let mut track = object(row);
    track["originalIndex"] = json!(index);
    track["title"] = json!(first_text(row, &["title", "name"]).unwrap_or_default());
    track["cover"] = json!(first_text(row, &["cover", "image_url"]).unwrap_or_default());
    track["source"] = json!("tidal");
    track["playable"] = json!(playable);
    track
}

fn tracks(rows: &Value) -> Result<Vec<Value>, CatalogError> {
    Ok(list(rows)?.iter().enumerate().map(|(index, row)| track(row, index)).collect())
}

fn recommendations(rows: &Value) -> Result<Vec<Value>, CatalogError> {
    let mut seen = HashSet::new();
    let shown = list(rows)?.iter().filter(|row| {
        let kind = row["type"].as_str().unwrap_or_default();
        let valid = match kind {
            "Playlist" => path_id(&row["id"]),
            "Album" | "Track" => numeric_id(&row["id"]),
            _ => false,
        };
        valid && truthy(&row["name"]) && seen.insert(format!("{kind}:{}", id_text(&row["id"])))
    });
    let shown: Vec<&Value> = shown.collect();
    Ok(shown
        .into_iter()
        .enumerate()
        .map(|(index, row)| if row["type"] == "Track" { track(row, index) } else { row.clone() })
        .collect())
}

fn squashed(v: &Value) -> String {
    trim(v.as_str().unwrap_or_default()).split_whitespace().collect::<Vec<_>>().join(" ").to_lowercase()
}

struct Shell {
    source: NucCatalog,
    library: Option<Rc<dyn Shelves>>,
    /// The sections each genre page has offered.
    sections: RefCell<HashMap<(String, String), HashSet<String>>>,
}

#[derive(Clone)]
pub struct Catalog(Rc<Shell>);

/// One read, valid only while its page and account last.
struct Reading<'a> {
    source: &'a NucCatalog,
    signal: AbortSignal,
    owner: String,
    radio: bool,
}

impl Reading<'_> {
    fn check(&self) -> Result<(), CatalogError> {
        let same = !self.signal.aborted()
            && self.source.account().as_ref() == Some(&self.owner)
            && (!self.radio || self.source.radio_visible());
        same.then_some(()).ok_or(CatalogError::Aborted)
    }

    async fn get(&self, feature: Feature, url: &str, timeout_ms: u32) -> Result<Rc<Value>, CatalogError> {
        self.check()?;
        let data = self.source.fetch(feature, url, timeout_ms, &self.signal).await?;
        self.check()?;
        if foreign(&data) {
            return Err(CatalogError::Unavailable);
        }
        Ok(data)
    }
}

impl Catalog {
    pub fn new(source: NucCatalog, library: Option<Rc<dyn Shelves>>) -> Self {
        Self(Rc::new(Shell { source, library, sections: RefCell::default() }))
    }

    pub fn account(&self) -> Option<String> {
        self.0.source.account()
    }

    pub fn radio_enabled(&self) -> bool {
        self.0.source.radio_visible()
    }

    fn reading(&self, signal: AbortSignal, radio: bool) -> Result<Reading<'_>, CatalogError> {
        let owner = self.account().ok_or(CatalogError::Unavailable)?;
        Ok(Reading { source: &self.0.source, signal, owner, radio })
    }

    pub async fn read(
        &self,
        route: &Route,
        query: Option<&str>,
        refresh: bool,
        signal: AbortSignal,
    ) -> Result<Page, CatalogError> {
        let radio = matches!(
            route,
            Route::Radio | Route::Mix { .. } | Route::TrackRadio { .. } | Route::ArtistRadio { .. }
        );
        if radio && !self.radio_enabled() {
            return Ok(Page { hidden: true, ..Page::default() });
        }
        let owned = match route {
            Route::Playlist { id, library: true } => Some((Shelf::Playlists, Some(id.as_str()))),
            Route::Collection { shelf } => Some((*shelf, None)),
            _ => None,
        };
        let library = self.0.library.as_ref().filter(|library| library.enabled());
        if let Some((shelf, key)) = owned.filter(|(_, key)| library.is_some() || key.is_some()) {
            let library = library.ok_or_else(|| CatalogError::Code("account_changed".into()))?;
            let owner = self.account();
            let image = library.shelf(shelf, key.map(str::to_owned)).await.map_err(CatalogError::Code)?;
            if signal.aborted() || self.account() != owner {
                return Err(CatalogError::Aborted);
            }
            return library_rows(image, shelf, key);
        }
        let reading = self.reading(signal, radio)?;
        match route {
            Route::Collection { shelf } => {
                let url = format!("/tidal/{}?wait=1", shelf.wire());
                let rows = reading.get(Feature::Collection, &url, 35000).await?;
                if *shelf == Shelf::Songs {
                    return Ok(Page { items: tracks(&rows)?, ..Page::default() });
                }
                let valid = if *shelf == Shelf::Playlists { path_id } else { numeric_id };
                let items = list(&rows)?.iter().filter(|row| valid(&row["id"])).cloned().collect();
                Ok(Page { items, ..Page::default() })
            }
            Route::Search => {
                let query = trim(query.unwrap_or_default());
                if query.is_empty() {
                    return Ok(Page::default());
                }
                let url = format!("/tidal/search?q={}&limit=30", encode_component(query));
                let data = reading.get(Feature::Search, &url, 4500).await?;
                let playlists = match data.get("playlists") {
                    Some(rows) => list(rows)?.iter().filter(|row| path_id(&row["id"])).cloned().collect(),
                    None => Vec::new(),
                };
                Ok(Page { items: tracks(&data["tracks"])?, playlists, ..Page::default() })
            }
            Route::Radio => {
                let home = reading.get(Feature::Home, "/tidal/home?wait=1&view=radio", 5000).await?;
                let personal = |shelf: &&Value| squashed(&shelf["title"]) == "personal radio stations";
                let mixes = list(&home)?.iter().find(personal).map(|shelf| &shelf["items"]);
                let items = match mixes.filter(|items| truthy(items)) {
                    Some(items) => list(items)?
                        .iter()
                        .filter(|row| path_id(&row["id"]) && squashed(&row["type"]) == "mix")
                        .cloned()
                        .collect(),
                    None => Vec::new(),
                };
                Ok(Page { items, ..Page::default() })
            }
            Route::Genres => {
                let url =
                    if refresh { "/tidal/explore/categories?refresh=1" } else { "/tidal/explore/categories" };
                let data = reading.get(Feature::Categories, url, 35000).await?;
                let genre = |row: &&Value| {
                    row["group"] == "genre"
                        && truthy(&row["label"])
                        && path_id(&row["id"])
                        && row["id"] != "featured"
                };
                let items = list(&data["categories"])?.iter().filter(genre).cloned().collect();
                Ok(Page { items, ..Page::default() })
            }
            Route::Genre { id, section } if word_id(id) && id != "featured" => {
                self.genre(&reading, id, section.as_deref()).await
            }
            Route::Artist { id } if numeric_id(&json!(id)) => {
                let rows = reading.get(Feature::Artist, &format!("/tidal/artist/{id}"), 8000).await?;
                if !valid_artist_rows(&rows, false) {
                    return Err(CatalogError::Unavailable);
                }
                Ok(Page { items: tracks(&rows)?, ..Page::default() })
            }
            Route::Album { id } => songs(&reading, Feature::AlbumTracks, "album", id, false).await,
            Route::Playlist { id, .. } => {
                songs(&reading, Feature::PlaylistTracks, "playlist", id, true).await
            }
            Route::Mix { id } => songs(&reading, Feature::MixTracks, "mix", id, true).await,
            Route::TrackRadio { id } => songs(&reading, Feature::TrackRadio, "radio/track", id, false).await,
            Route::ArtistRadio { id } => {
                songs(&reading, Feature::ArtistRadio, "radio/artist", id, false).await
            }
            _ => Err(CatalogError::Unavailable),
        }
    }

    /// An artist's albums, read apart from the songs because they take much longer.
    pub async fn albums(&self, artist: &str, signal: AbortSignal) -> Result<Page, CatalogError> {
        let reading = self.reading(signal, false)?;
        let rows = reading.get(Feature::Artist, &format!("/tidal/artist/{artist}/albums"), 30000).await?;
        if !valid_artist_rows(&rows, true) {
            return Err(CatalogError::Unavailable);
        }
        Ok(Page { items: list(&rows)?.clone(), ..Page::default() })
    }

    async fn genre(
        &self,
        reading: &Reading<'_>,
        id: &str,
        section: Option<&str>,
    ) -> Result<Page, CatalogError> {
        let key = (reading.owner.clone(), id.to_owned());
        let mut url = format!("/tidal/explore/category?id={}", encode_component(id));
        if let Some(section) = section {
            if !self.0.sections.borrow().get(&key).is_some_and(|known| known.contains(section)) {
                return Err(CatalogError::Unavailable);
            }
            url = format!("{url}&section={}", encode_component(section));
        }
        let data = reading.get(Feature::Category, &url, 35000).await?;
        let (category, part) = (&data["category"], &data["section"]);
        if foreign(category)
            || foreign(part)
            || category["id"] != id
            || section.is_some_and(|s| part["id"] != s)
        {
            return Err(CatalogError::Unavailable);
        }
        let items = recommendations(&data["items"])?;
        let mut sections = Vec::new();
        if section.is_none() {
            for row in data.get("sections").filter(|v| truthy(v)).map_or(Ok(&Vec::new()), list)? {
                let known = row["more_id"].as_str().is_some_and(section_id) && truthy(&row["title"]);
                if known && !recommendations(&row["items"])?.is_empty() {
                    sections.push(row.clone());
                }
            }
            let offered =
                sections.iter().filter_map(|row| row["more_id"].as_str().map(str::to_owned)).collect();
            self.0.sections.borrow_mut().insert(key, offered);
        }
        let title = text(&part["label"]).or_else(|| text(&category["label"]));
        Ok(Page { items, sections, title, ..Page::default() })
    }
}

async fn songs(
    reading: &Reading<'_>,
    feature: Feature,
    path: &str,
    id: &str,
    named: bool,
) -> Result<Page, CatalogError> {
    if !(if named { word_id(id) } else { numeric_id(&json!(id)) }) {
        return Err(CatalogError::Unavailable);
    }
    let data = reading.get(feature, &format!("/tidal/{path}/{id}"), 15000).await?;
    if data["complete"] == false {
        return Err(CatalogError::Unavailable);
    }
    Ok(Page {
        items: tracks(if data.is_array() { &data } else { &data["tracks"] })?,
        title: first_text(&data, &["title", "name", "playlist_name"]).map(str::to_owned),
        artist: text(&data["artist_name"]),
        artist_id: Some(id_text(&data["artist_id"])).filter(|id| numeric_id(&json!(id))),
        cover: text(&data["collection_cover"]),
        ..Page::default()
    })
}

/// The player already read every shelf and playlist in this visit. Repeated and
/// unavailable positions stay, because edits name them by position.
fn library_rows(image: Image, shelf: Shelf, key: Option<&str>) -> Result<Page, CatalogError> {
    let body = image.body.clone();
    let collection = &body["collection"];
    let code = |code: &str| CatalogError::Code(code.into());
    if key.is_none() && shelf == Shelf::Playlists {
        let playlists = list(&collection["playlists"])?;
        let row = |p: &Value| {
            let mut row = object(p);
            row["id"] = p["key"].clone();
            row["sub_title"] =
                json!(safe_int(&p["count"]).map(|n| tr_format!("{n} 首", "{n} tracks")).unwrap_or_default());
            row
        };
        return Ok(Page {
            items: playlists.iter().map(row).collect(),
            library: Some(image),
            ..Page::default()
        });
    }
    let playlist = match key {
        Some(key) => Some(
            list(&collection["playlists"])?
                .iter()
                .find(|p| p["key"] == key)
                .ok_or_else(|| code("stale_revision"))?,
        ),
        None => None,
    };
    let kind = match shelf {
        _ if playlist.is_some() => "track",
        Shelf::Albums => "album",
        Shelf::Artists => "artist",
        _ => "track",
    };
    let rows = playlist.map_or_else(|| &collection[format!("{kind}s")], |p| &p["tracks"]);
    let issues = body["issues"].as_array().map_or(&[][..], Vec::as_slice);
    let row = |(index, row): (usize, &Value)| {
        let place = index as u64 + 1;
        if !numeric_id(&row["id"]) || (playlist.is_some() && safe_int(&row["position"]) != Some(place)) {
            return Err(code("invalid_request"));
        }
        let unavailable = issues.iter().any(|issue| {
            issue["id"] == row["id"]
                && match key {
                    Some(key) => issue["playlist_key"] == key && safe_int(&issue["position"]) == Some(place),
                    None => !truthy(&issue["playlist_key"]) && issue["kind"] == kind,
                }
        });
        let mut item = object(row);
        item["unavailable"] = json!(unavailable);
        item["playable"] = body["can_start"].clone();
        Ok(if kind == "track" { track(&item, index) } else { item })
    };
    let items = list(rows)?.iter().enumerate().map(row).collect::<Result<_, _>>()?;
    Ok(Page { items, playlist: playlist.cloned(), library: Some(image), ..Page::default() })
}

type Fold<'a> = &'a dyn Fn(&str) -> String;

/// Whether the title contains the folded query.
pub fn named(item: &Value, query: &str, fold: Fold) -> bool {
    fold(first_text(item, &["title", "name"]).unwrap_or_default()).contains(query)
}

/// Whether the title or the artist contains the folded query.
pub fn credited(item: &Value, query: &str, fold: Fold) -> bool {
    named(item, query, fold) || fold(item["artist"].as_str().unwrap_or_default()).contains(query)
}

pub struct Matches {
    pub rows: Vec<Value>,
    /// Songs, albums, artists and playlists.
    pub counts: [usize; 4],
}

/// Search the library already in memory. Only the open shelf needs rows to show.
pub fn collection_matches(page: &Page, shelf: Shelf, query: &str, fold: Fold) -> Matches {
    let mut found = Matches { rows: Vec::new(), counts: [0; 4] };
    let Some(image) = &page.library else { return found };
    for (slot, id) in Shelf::ALL.into_iter().enumerate() {
        let key = ["tracks", "albums", "artists", "playlists"][slot];
        let matches = if matches!(id, Shelf::Songs | Shelf::Albums) { credited } else { named };
        for (index, item) in image.body["collection"][key].as_array().into_iter().flatten().enumerate() {
            let songs = item["tracks"].as_array().filter(|_| id == Shelf::Playlists);
            let hits = songs.map_or(0, |songs| songs.iter().filter(|t| credited(t, query, fold)).count());
            if hits == 0 && !matches(item, query, fold) {
                continue;
            }
            if let Some(mut row) = page.items.get(index).filter(|_| id == shelf).cloned() {
                if id == Shelf::Songs {
                    // Matched favorites play as a queue of their own.
                    row["originalIndex"] = json!(found.counts[slot]);
                }
                if hits > 0 {
                    row["hits"] = json!(hits);
                }
                found.rows.push(row);
            }
            found.counts[slot] += 1;
        }
    }
    found
}
