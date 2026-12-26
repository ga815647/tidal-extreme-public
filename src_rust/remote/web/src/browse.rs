//! Radio, search, genres and the pages of an artist, album, playlist or Mix.
//!
//! Each history entry keeps its query, filter and place. The page draws a whole reply at
//! once, then puts the focus and the scroll back where the listener left them.

use crate::app::{App, Entry, Page as Mount};
use crate::dom::{
    closest, enter, find, find_all, focus, is_active, mount as add, prefers_reduced_motion, try_find, Line,
    Mounted, Slot,
};
use crate::fold::fold;
use crate::player::Player;
use crate::rows::Menu;
use leptos::prelude::*;
use remote_core::catalog::{credited, id_text, named, numeric_id, CatalogError, Page, Route, Shelves};
use remote_core::contract::Snapshot;
use remote_core::io::{AbortHandle, AbortSignal, Host, Timer};
use remote_core::json::trim;
use remote_core::language::tr;
use remote_core::library::explain;
use remote_core::listen::Subscription;
use remote_core::queue::ContextKind;
use remote_core::tr_format;
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet};
use std::rc::Rc;
use wasm_bindgen::JsCast;
use web_sys::{HtmlElement, HtmlInputElement, KeyboardEvent};

/// The search inside the Collection. It ends with the login it began under.
#[derive(Clone)]
pub struct Search {
    pub scope: AbortSignal,
    pub text: RefCell<String>,
}

/// The removal of the playlist on this page.
#[derive(Clone)]
pub struct Removal {
    pub text: String,
    pub busy: bool,
}

#[derive(Clone)]
enum Albums {
    Loading,
    Failed,
    Ready(Rc<Page>),
}

type Seed = [Option<String>; 6];

pub struct Browse {
    pub app: Rc<App>,
    pub entry: Rc<Entry>,
    owner: Option<String>,
    root: HtmlElement,
    status: Line,
    pub title: Line,
    pub count: Line,
    /// How many matches each shelf of the Collection has.
    pub matches: RwSignal<[String; 4]>,
    results: RwSignal<bool>,
    discography: RwSignal<Option<&'static str>>,
    parts: RefCell<Option<Parts>>,
    control: RefCell<AbortHandle>,
    timer: RefCell<Option<Timer>>,
    pub menu: RefCell<Option<Menu>>,
    selection: RefCell<Option<(u64, RwSignal<Option<bool>>)>>,
    requests: Cell<u64>,
    /// The Collection's reply, to filter again without reading it.
    pub shelf: RefCell<Option<Rc<Page>>>,
    pub removal: RefCell<Option<Removal>>,
    pub composing: Cell<bool>,
    pub collection_title: RefCell<Option<String>>,
    sent: RefCell<Option<String>>,
    restored: Cell<bool>,
    /// Where the listener was when an album they came from was still missing.
    awaiting_album: RefCell<Option<(Option<HtmlElement>, i32)>>,
    seed: RefCell<Option<Seed>>,
    disposed: Cell<bool>,
}

/// The parts of the page that are filled later.
struct Parts {
    content: Slot,
    seeds: Slot,
    albums: Option<Slot>,
    _follow: Option<Subscription>,
    _page: Mounted,
}

pub fn label(route: &Route) -> &'static str {
    match route {
        Route::Radio => tr("個人電台", "My radio"),
        Route::Genres => tr("探索曲風", "Explore genres"),
        Route::Search => tr("搜尋", "Search"),
        Route::Artist { .. } => tr("歌手", "Artists"),
        Route::Album { .. } => tr("專輯", "Albums"),
        Route::Collection { .. } => tr("我的收藏", "My collection"),
        Route::Playlist { .. } => tr("歌單", "Playlists"),
        Route::Genre { .. } => tr("曲風", "Genres"),
        Route::Mix { .. } => "Mix",
        Route::TrackRadio { .. } => tr("歌曲電台", "Track radio"),
        Route::ArtistRadio { .. } => tr("歌手電台", "Artist radio"),
        Route::Now | Route::Queue => "",
    }
}

/// The first of `keys` holding visible text.
pub fn words<'a>(item: &'a Value, keys: &[&str]) -> Option<&'a str> {
    keys.iter().filter_map(|key| item[*key].as_str()).find(|text| !text.is_empty())
}

pub fn detail(route: &Route) -> bool {
    !matches!(route, Route::Radio | Route::Genres | Route::Search | Route::Collection { .. })
}

/// Covers used by one genre only. A shared placeholder says nothing about either.
fn genre_artwork(items: &[Value]) -> HashSet<String> {
    let cover = |url: &str| {
        let Some(id) = url.strip_prefix("https://resources.tidal.com/images/") else { return false };
        let Some(id) = id.strip_suffix("/320x320.jpg") else { return false };
        let parts: Vec<&str> = id.split('/').collect();
        let hex = |part: &&str| part.bytes().all(|c| c.is_ascii_hexdigit());
        parts.iter().map(|part| part.len()).eq([8, 4, 4, 4, 12]) && parts.iter().all(hex)
    };
    let mut uses: HashMap<&str, u32> = HashMap::new();
    for url in items.iter().filter_map(|item| item["image_url"].as_str()).filter(|url| cover(url)) {
        *uses.entry(url).or_default() += 1;
    }
    uses.into_iter().filter(|(_, count)| *count == 1).map(|(url, _)| url.to_owned()).collect()
}

pub fn mount(app: &Rc<App>, entry: &Rc<Entry>) -> Mount {
    let page = Browse::open(app, entry);
    Mount { leave: Box::new(move || page.leave()) }
}

impl Browse {
    fn open(app: &Rc<App>, entry: &Rc<Entry>) -> Rc<Self> {
        let route = entry.route.borrow().clone();
        let own = matches!(route, Route::Playlist { library: true, .. });
        let plain = own || matches!(route, Route::Album { .. } | Route::Artist { .. });
        let title = entry.title.clone().filter(|_| !plain).unwrap_or_else(|| label(&route).to_owned());
        let page = Rc::new(Self {
            app: app.clone(),
            entry: entry.clone(),
            owner: app.catalog.borrow().account(),
            root: app.main.clone(),
            status: Line::default(),
            title: Line::new(&title),
            count: Line::default(),
            matches: RwSignal::new(Default::default()),
            results: RwSignal::new(false),
            discography: RwSignal::new(None),
            parts: RefCell::default(),
            control: RefCell::default(),
            timer: RefCell::default(),
            menu: RefCell::default(),
            selection: RefCell::default(),
            requests: Cell::new(0),
            shelf: RefCell::default(),
            removal: RefCell::default(),
            composing: Cell::new(false),
            collection_title: RefCell::new(entry.title.clone().filter(|_| !own)),
            sent: RefCell::default(),
            restored: Cell::new(false),
            awaiting_album: RefCell::default(),
            seed: RefCell::default(),
            disposed: Cell::new(false),
        });
        let artist = matches!(route, Route::Artist { .. });
        let shown = {
            let page = page.clone();
            add(&app.main, move || page.frame(artist))
        };
        app.main.set_scroll_top(0);
        page.status.bind(try_find(&app.main, ".next-browse > .b-status"));
        page.title.bind(try_find(&app.main, ".b-head h2"));
        page.count.bind(try_find(&app.main, ".b-head > small"));
        let part = |css: &str| find::<HtmlElement>(&app.main, css);
        let follow = (route == Route::Radio).then(|| {
            let page = Rc::downgrade(&page);
            app.playback.subscribe(Rc::new(move |s| {
                if let Some(page) = page.upgrade() {
                    page.update_seeds(s);
                }
            }))
        });
        page.parts.replace(Some(Parts {
            content: Slot::new(part(".next-browse > [data-part=content]")),
            seeds: Slot::new(part(".next-browse > [data-part=seeds]")),
            albums: artist.then(|| Slot::new(part(".next-browse > section"))),
            _follow: follow,
            _page: shown,
        }));
        match route {
            Route::Collection { .. } => {
                page.focus_collection_header();
                page.load(0);
            }
            Route::Search => page.start_search(),
            _ => page.load(0),
        }
        if entry.route.borrow().clone() == Route::Radio {
            page.update_seeds(&app.playback.get());
        }
        page
    }

    fn leave(self: Rc<Self>) {
        if self.restored.get() {
            self.entry.scroll_top.set(self.root.scroll_top());
        }
        self.disposed.set(true);
        self.cancel();
        let parts = self.parts.take();
        if let Some(parts) = &parts {
            parts.seeds.clear();
        }
        drop(parts);
    }

    pub fn route(&self) -> Route {
        self.entry.route.borrow().clone()
    }

    pub fn current(&self) -> bool {
        !self.disposed.get() && self.app.catalog.borrow().account() == self.owner
    }

    pub fn signal(&self) -> AbortSignal {
        self.control.borrow().signal()
    }

    pub fn own_library(&self) -> bool {
        let own = matches!(self.route(), Route::Collection { .. } | Route::Playlist { library: true, .. });
        own && self.app.library.enabled()
    }

    fn frame(self: &Rc<Self>, artist: bool) -> impl IntoView {
        let (results, discography) = (self.results, self.discography);
        let kept = self.entry.clone();
        let remember = move |event: web_sys::FocusEvent| {
            if let Some(key) = closest::<HtmlElement>(&event, "[data-focus-key]") {
                kept.focus_key.replace(key.get_attribute("data-focus-key"));
            }
        };
        let page = self.clone();
        let escape = move |event: KeyboardEvent| {
            if event.key() != "Escape" {
                return;
            }
            let searching = page.entry.search.borrow().is_some();
            if searching && (page.composing.get() || event.is_composing()) {
                event.stop_propagation();
            } else if page.menu.borrow().is_some() {
                event.stop_propagation();
                page.close_menu();
            }
        };
        let route = self.route();
        view! {
            <div class="next-browse" on:focusin=remember on:keydown=escape>
                <div class="b-head">{self.head()}</div>
                {match route {
                    Route::Collection { .. } => Some(self.shelves().into_any()),
                    Route::Search => Some(self.search_field().into_any()),
                    _ => None,
                }}
                <div data-part="seeds"></div>
                <p class="b-status" role="status"></p>
                <div data-part="content" data-results=move || results.get().then_some("")></div>
                {artist.then(|| view! { <section data-artist-albums=move || discography.get()></section> })}
            </div>
        }
    }

    fn head(self: &Rc<Self>) -> AnyView {
        let heading = || view! { <h2></h2><small></small> };
        let route = self.route();
        if detail(&route) {
            let app = self.app.clone();
            return view! {
                <button type="button" class="b-back" aria-label={tr("返回清單", "Back to list")} on:click=move |_| app.back()>"‹"</button>
                {heading()}
            }
            .into_any();
        }
        if matches!(route, Route::Collection { .. }) && self.app.library.enabled() {
            return self.collection_head(heading().into_any());
        }
        heading().into_any()
    }

    // State shared by the drawings

    pub fn say(&self, text: impl Into<String>) {
        self.tell(text, false);
    }

    /// Say something under the title. `busy` while the page waits for it to end.
    pub fn tell(&self, text: impl Into<String>, busy: bool) {
        self.status.set(text);
        self.status.attribute("aria-busy", if busy { "true" } else { "false" });
    }

    pub fn close_menu(&self) {
        let menu = self.menu.take();
        if let Some(menu) = menu {
            menu.close();
        }
    }

    /// Mark the row whose reply is awaited. The last tap has it, even on the same song.
    pub fn select(&self, busy: Option<RwSignal<Option<bool>>>) -> u64 {
        let request = self.requests.get() + 1;
        self.requests.set(request);
        let last = self.selection.replace(busy.map(|busy| (request, busy)));
        if let Some((_, last)) = last {
            last.try_set(Some(false));
        }
        if let Some(busy) = busy {
            busy.set(Some(true));
        }
        request
    }

    pub fn selected(&self, request: u64) -> bool {
        self.selection.borrow().as_ref().is_some_and(|(now, _)| *now == request)
    }

    /// Open another page, and remember the control that led there.
    pub fn go(&self, mut next: Entry, key: &str) {
        if !self.current() {
            return;
        }
        self.entry.focus_key.replace(Some(key.to_owned()));
        self.entry.scroll_top.set(self.root.scroll_top());
        let nested = matches!(
            *next.route.borrow(),
            Route::Album { .. } | Route::Artist { .. } | Route::Playlist { .. }
        );
        if nested && self.app.library.enabled() {
            next.shelf = match self.route() {
                Route::Collection { shelf } => Some(shelf),
                _ => self.entry.shelf,
            };
        }
        self.app.navigate(next);
    }

    fn target(&self, key: &str) -> Option<HtmlElement> {
        let marked = find_all(&self.root, "[data-focus-key]");
        marked.into_iter().find(|el| el.get_attribute("data-focus-key").as_deref() == Some(key))
    }

    fn restore(&self) {
        self.restored.set(true);
        let key = self.entry.focus_key.borrow().clone();
        if let Some(target) = key.and_then(|key| self.target(&key)) {
            focus(&target);
        }
        self.root.set_scroll_top(self.entry.scroll_top.get());
    }

    pub fn cancel(&self) {
        self.shelf.take();
        self.matches.set(Default::default());
        self.restored.set(false);
        self.select(None);
        self.timer.take();
        let last = self.control.take();
        last.abort();
        self.menu.take();
        self.awaiting_album.take();
        if let Some(parts) = &*self.parts.borrow() {
            parts.content.clear();
            if let Some(albums) = &parts.albums {
                albums.clear();
            }
        }
        self.results.set(false);
        self.count.set("");
        self.say("");
    }

    fn show<N: IntoView + 'static>(&self, content: impl FnOnce() -> N + 'static)
    where
        N::State: 'static,
    {
        if let Some(parts) = &*self.parts.borrow() {
            parts.content.show(content);
        }
    }

    // Loading

    /// Read this page. `direction` is where a new shelf lies from the last one.
    pub fn load(self: &Rc<Self>, direction: i32) {
        self.cancel();
        if !self.current() {
            return;
        }
        let route = self.route();
        let signal = self.signal();
        let text = match route {
            Route::Radio => tr("正在載入個人 Mix…", "Loading personal mixes…"),
            Route::Search => tr("正在搜尋歌曲和歌單…", "Searching tracks and playlists…"),
            Route::Genres => tr("正在載入曲風…", "Loading genres…"),
            Route::Artist { .. } => tr("正在載入歌曲…", "Loading tracks…"),
            Route::Collection { .. } => tr("正在載入收藏…", "Loading collection…"),
            _ => tr("載入中…", "Loading…"),
        };
        self.tell(text, true);
        let page = self.clone();
        let work = async move {
            let data = page.read(&signal).await;
            if !page.current() || signal.aborted() {
                return;
            }
            match data {
                Ok(data) if data.library.as_ref().is_some_and(|image| image.checking) => {
                    page.draw(Rc::new(data));
                    page.finish_check(&signal).await;
                }
                Ok(data) => {
                    if let Some(image) = &data.library {
                        page.app.favorites.sync_shelf(&image.body);
                    }
                    page.draw(Rc::new(data));
                    page.arrive(direction);
                }
                Err(error) => page.fail(&route, error),
            }
        };
        leptos::task::spawn_local(work);
        if matches!(self.route(), Route::Artist { .. }) {
            self.load_albums();
        }
    }

    async fn read(&self, signal: &AbortSignal) -> Result<Page, CatalogError> {
        let (route, query) = (self.route(), self.entry.query.borrow().clone());
        let catalog = self.app.catalog.borrow().clone();
        catalog.read(&route, Some(&query), self.entry.refresh, signal.clone()).await
    }

    /// Draw the library again once the check that was running has ended.
    async fn finish_check(self: &Rc<Self>, signal: &AbortSignal) {
        self.app.library.settled().await;
        if !self.current() || signal.aborted() {
            return;
        }
        // A complete refresh can show the removal before its own reply arrives.
        let busy = self.removal.borrow().as_ref().is_some_and(|removal| removal.busy);
        if let (true, Route::Playlist { id, .. }) = (busy, self.route()) {
            let lists = self.app.library.current().filter(|state| state["collection_complete"] == true);
            let gone = lists.is_some_and(|state| {
                let lists = state["collection"]["playlists"].as_array();
                lists.is_some_and(|lists| !lists.iter().any(|p| p["key"] == id.as_str()))
            });
            if gone && self.app.library.removing(&id) {
                return;
            }
        }
        // Only this page takes the result, with every edit made meanwhile.
        let data = self.read(signal).await;
        if !self.current() || signal.aborted() {
            return;
        }
        match data {
            Ok(data) => {
                self.entry.scroll_top.set(self.root.scroll_top());
                self.draw(Rc::new(data));
            }
            Err(error) => self.fail(&self.route(), error),
        }
    }

    fn fail(self: &Rc<Self>, route: &Route, error: CatalogError) {
        if self.own_library() {
            self.cancel();
            if detail(route) {
                self.title.set(label(route));
            }
            let code = if let CatalogError::Code(code) = &error { code } else { "request_failed" };
            return self.say(tr_format!(
                "{} 請確認設定，再重新進入收藏。",
                "{} Check Settings and reopen your collection.",
                explain(code)
            ));
        }
        if matches!(route, Route::Genre { .. }) && error == CatalogError::Status(404) {
            return self.app.navigate(Entry { refresh: true, ..Entry::new(Route::Genres) });
        }
        self.say(match route {
            Route::TrackRadio { .. } => tr(
                "這首歌的電台暫時無法使用。可返回試試歌手電台。",
                "Track radio is unavailable. Try artist radio instead.",
            ),
            Route::ArtistRadio { .. } => tr(
                "這位歌手的電台暫時無法使用。可返回試試其他歌曲。",
                "Artist radio is unavailable. Try a different track.",
            ),
            Route::Artist { .. } => {
                tr("無法載入歌曲，請稍後再試。", "Could not load tracks. Try again later.")
            }
            _ => tr("無法載入，請稍後再試。", "Could not load. Try again later."),
        });
        let page = self.clone();
        let retry = move |_| page.load(0);
        self.show(move || view! { <button type="button" aria-label={tr("重試", "Retry")} on:click=retry>{tr("重試", "Retry")}</button> });
    }

    fn arrive(&self, direction: i32) {
        if direction == 0 || !matches!(self.route(), Route::Collection { .. }) || prefers_reduced_motion() {
            return;
        }
        let width = window().inner_width().ok().and_then(|w| w.as_f64()).unwrap_or(0.0);
        let step = f64::from(direction) * (width * 0.035).min(16.0);
        if let Some(parts) = &*self.parts.borrow() {
            enter(&parts.content.parent, &format!("translateX({step}px)"), 0.35, 165.0);
        }
    }

    // Drawing

    pub fn draw(self: &Rc<Self>, data: Rc<Page>) {
        self.menu.take();
        self.say("");
        let route = self.route();
        if let Some(playlist) = data.playlist.as_ref().filter(|_| self.own_library()) {
            let name = words(playlist, &["name"]).unwrap_or(tr("無標題", "Untitled")).to_owned();
            self.collection_title.replace(Some(name.clone()));
            self.title.set(name);
        }
        if data.hidden {
            self.show(|| ());
            return self.say(tr("目前未啟用個人電台。", "Personal radio is disabled."));
        }
        if detail(&route) && !matches!(route, Route::Genre { .. }) {
            self.count.set(tr_format!("{} 首", "{} tracks", data.items.len()));
        }
        let page = self.clone();
        let reply = data.clone();
        self.show(move || match page.route() {
            Route::Search => page.search_results(&reply),
            Route::Collection { shelf } => page.shelf_rows(reply, shelf),
            Route::Radio | Route::Genres => page.tiles(&reply),
            Route::Genre { .. } => page.genre(&reply),
            _ => page.details(reply, None),
        });
        if route == Route::Radio {
            self.update_seeds(&self.app.playback.get());
        }
        if let Some(image) = data.library.as_ref().filter(|image| !image.checking) {
            if image.body["mode"] == "sync" && image.body["status"] != "initial" {
                if image.body["status"] == "daily_failed" || image.refresh_failed {
                    self.say(tr("無法同步", "Unable to sync"));
                }
            } else if let Some(reason) = &image.reason {
                self.say(explain(reason));
            }
        }
        // The check can draw the same page before or after an edit fails. The new
        // controls keep the notice.
        let removal = self.removal.borrow().clone();
        if let Some(removal) = removal {
            self.tell(removal.text, removal.busy);
        }
        self.restore();
        let key = self.entry.focus_key.borrow().clone().filter(|key| key.starts_with("album-"));
        let awaited =
            matches!(route, Route::Artist { .. }) && key.is_some_and(|key| self.target(&key).is_none());
        if awaited {
            self.awaiting_album.replace(Some((crate::dom::active_element(), self.root.scroll_top())));
        }
    }

    fn tiles(self: &Rc<Self>, data: &Page) -> AnyView {
        let genres = self.route() == Route::Genres;
        let covers = if genres { genre_artwork(&data.items) } else { HashSet::new() };
        if data.items.is_empty() {
            self.say(if genres {
                tr("目前沒有曲風。", "No genres available.")
            } else {
                tr("目前沒有個人 Mix。", "No personal mixes yet.")
            });
        } else if genres {
            self.count.set(tr_format!("{} 種", "{} genres", data.items.len()));
        }
        let kind = if genres { "genre" } else { "mix" };
        let rows = data.items.iter().map(|item| self.link(item, kind, Some(&covers))).collect_view();
        view! { <div class=if genres { "b-genres" } else { "b-tiles" }>{rows}</div> }.into_any()
    }

    /// Buttons that show part of the reply already here.
    fn filters(
        self: &Rc<Self>,
        data: &Page,
        choices: Vec<(&'static str, &'static str, Option<usize>)>,
        name: Option<&'static str>,
    ) -> AnyView {
        let data = Rc::new(data.clone());
        let chosen = self.entry.filter.borrow().clone().unwrap_or_default();
        let choice = |(kind, label, size): (&'static str, &'static str, Option<usize>)| {
            let key = format!("filter-{kind}");
            let (page, data, focus_key) = (self.clone(), data.clone(), key.clone());
            let choose = move |_| {
                if !page.current() || page.entry.filter.borrow().as_deref() == Some(kind) {
                    return;
                }
                page.entry.filter.replace(Some(kind.to_owned()));
                page.entry.focus_key.replace(Some(focus_key.clone()));
                page.entry.scroll_top.set(0);
                page.draw(data.clone());
            };
            let text = size.map_or(label.to_owned(), |size| format!("{label} {size}"));
            view! {
                <button type="button" aria-label=label data-focus-key=key disabled=size == Some(0)
                    aria-pressed=(chosen == kind).to_string() aria-description=size.map(|size| size.to_string())
                    on:click=choose>{text}</button>
            }
        };
        let role = name.map(|_| "group");
        view! { <div class="b-filters" role=role aria-label=name>{choices.into_iter().map(choice).collect_view()}</div> }
            .into_any()
    }

    fn search_results(self: &Rc<Self>, data: &Page) -> AnyView {
        self.title.set(tr("搜尋結果", "Search results"));
        let (songs, lists) = (data.items.len(), data.playlists.len());
        if songs + lists == 0 {
            self.say(tr(
                "找不到歌曲或歌單，試試其他關鍵字。",
                "No tracks or playlists found. Try another search.",
            ));
            return ().into_any();
        }
        self.results.set(true);
        let chosen = self.entry.filter.borrow().is_some();
        if songs == 0 {
            self.entry.filter.replace(Some("playlist".into()));
        } else if lists == 0 || !chosen {
            self.entry.filter.replace(Some("track".into()));
        }
        let choices = vec![
            ("track", tr("歌曲", "Tracks"), Some(songs)),
            ("playlist", tr("歌單", "Playlists"), Some(lists)),
        ];
        let filters = self.filters(data, choices, Some(tr("搜尋類別", "Search categories")));
        let rows = if self.entry.filter.borrow().as_deref() == Some("playlist") {
            data.playlists.iter().map(|item| self.link(item, "playlist", None)).collect_view()
        } else {
            data.items.iter().map(|item| self.track_row(item, None, None)).collect_view()
        };
        view! { {filters}{rows} }.into_any()
    }

    fn genre(self: &Rc<Self>, data: &Page) -> AnyView {
        let title = data.title.clone().or_else(|| self.entry.title.clone());
        self.title.set(title.unwrap_or_else(|| tr("曲風", "Genres").into()));
        let kind = |item: &Value| item["type"].as_str().unwrap_or_default().to_lowercase();
        let kinds: HashSet<String> = data.items.iter().map(kind).collect();
        let known = self.entry.filter.borrow().as_ref().is_some_and(|filter| kinds.contains(filter));
        if !known {
            self.entry.filter.replace(Some("all".into()));
        }
        let chosen = self.entry.filter.borrow().clone().unwrap_or_default();
        let all = [
            ("all", tr("全部", "All")),
            ("playlist", tr("歌單", "Playlists")),
            ("album", tr("專輯", "Albums")),
            ("track", tr("單曲", "Singles")),
        ];
        let choices = all.into_iter().filter(|(name, _)| *name == "all" || kinds.contains(*name));
        let filters = if kinds.is_empty() {
            self.say(tr("這個曲風暫無推薦，請返回重選。", "No recommendations for this genre. Try another."));
            None
        } else {
            Some(self.filters(data, choices.map(|(name, label)| (name, label, None)).collect(), None))
        };
        let shown = |item: &&Value| chosen == "all" || kind(item) == chosen;
        let rows = data.items.iter().filter(shown).map(|item| match kind(item).as_str() {
            "track" => self.track_row(item, None, None),
            "album" => self.link(item, "album", None),
            _ => self.link(item, "playlist", None),
        });
        let more = data.sections.iter().filter(|section| {
            let items = section["items"].as_array();
            chosen == "all" || items.is_some_and(|items| items.iter().any(|item| kind(item) == chosen))
        });
        let more = more.map(|section| {
            let name = words(section, &["title"]).unwrap_or_default().to_owned();
            let id = section["more_id"].as_str().unwrap_or_default().to_owned();
            let key = format!("section-{id}");
            let (page, focus_key, title, filter) = (self.clone(), key.clone(), name.clone(), chosen.clone());
            let open = move |_| {
                let Route::Genre { id: genre, .. } = page.route() else { return };
                let route = Route::Genre { id: genre, section: Some(id.clone()) };
                let next = Entry::titled(route, Some(title.clone()));
                next.filter.replace(Some(filter.clone()));
                page.go(next, &focus_key);
            };
            let text = tr_format!("更多 {name}", "More by {name}");
            view! {
                <button type="button" aria-label=text.clone() data-focus-key=key on:click=open>{text.clone()}</button>
            }
        });
        view! { {filters}{rows.collect_view()}{more.collect_view()} }.into_any()
    }

    /// The songs of one artist, album, playlist, Mix or station. `rows` are the songs
    /// shown, if the Collection's search hides others.
    pub fn details(self: &Rc<Self>, data: Rc<Page>, rows: Option<Vec<Value>>) -> AnyView {
        let route = self.route();
        let artist = matches!(route, Route::Artist { .. });
        let items = Rc::new(rows.unwrap_or_else(|| data.items.clone()));
        if self.collection_title.borrow().is_none() {
            self.collection_title.replace(data.title.clone());
        }
        let header = match &route {
            Route::Artist { id } | Route::Album { id } => Some(self.hero(&data, &items, id, artist)),
            _ => None,
        };
        // The queue keeps details by ID, so two rows that disagree cannot both be sent.
        let mut known = HashMap::new();
        let conflict = items.iter().any(|item| {
            let playable = item["playable"] == true;
            *known.entry(id_text(&item["id"])).or_insert(playable) != playable
        });
        if conflict {
            self.say(tr(
                "同一首歌的可播狀態不一致，暫時無法整批播放。",
                "Track availability is inconsistent. Group playback is unavailable.",
            ));
        }
        let start = items.iter().find(|item| !conflict && item["playable"] == true).cloned();
        let search = self.entry.search.borrow().as_ref().map(|search| fold(&search.text.borrow()));
        let query = search
            .filter(|query| !query.is_empty() && matches!(route, Route::Playlist { library: true, .. }));
        let found = query.map(|query| {
            let found: Vec<Value> = items.iter().filter(|t| credited(t, &query, &fold)).cloned().collect();
            let by_name = data.playlist.as_ref().is_some_and(|p| named(p, &query, &fold));
            // A refresh may remove the last matching song while the name still matches.
            (found, by_name)
        });
        let found = found.filter(|(found, by_name)| !found.is_empty() || !by_name).map(|(found, _)| found);
        let play = match (&found, &start) {
            (Some(found), _) => {
                self.count.set(tr_format!("{} 首符合", "{} matches", found.len()));
                let (page, data) = (self.clone(), data.clone());
                let all = move |_| {
                    page.entry.search.take();
                    page.entry.scroll_top.set(0);
                    page.draw(data.clone());
                };
                Some(
                    view! { <button type="button" aria-label={tr("顯示全部", "Show all")} on:click=all>{tr("顯示全部", "Show all")}</button> }
                        .into_any(),
                )
            }
            (None, Some(start)) => Some(self.play_all(start.clone(), items.clone())),
            _ => None,
        };
        let hearts = self.page_heart(&route);
        let whole = start.is_some().then(|| items.clone());
        let menu = matches!(route, Route::Album { .. } | Route::Playlist { .. } | Route::Mix { .. });
        let menu = if menu { self.detail_menu(&data, whole) } else { None };
        let radio = match &route {
            Route::Artist { id } => {
                let name = self.collection_title.borrow().clone();
                Some(self.radio_links(&json!({"artistId": id, "artist": name}), None, false))
            }
            _ => None,
        };
        if items.is_empty() {
            self.say(tr("目前沒有歌曲。", "No tracks yet."));
        }
        let popular =
            (artist && !items.is_empty()).then(|| view! { <h3>{tr("熱門歌曲", "Top tracks")}</h3> });
        let searched = found.is_some();
        let rows = found.as_ref().unwrap_or(&items).iter().map(|item| {
            let mut item = item.clone();
            if conflict {
                item["playable"] = json!(false);
            }
            let place = item["position"].as_u64().filter(|_| searched);
            self.track_row(&item, Some(items.clone()), place)
        });
        let rows = rows.collect_view();
        view! { {header}<div class="b-actions">{play}{hearts}{menu}{radio}</div>{popular}{rows} }.into_any()
    }

    fn hero(self: &Rc<Self>, data: &Page, items: &[Value], id: &str, artist: bool) -> AnyView {
        let (own, name) = if artist { ("artist_id", "artist") } else { ("album_id", "album") };
        let mut title = self.collection_title.borrow().clone();
        title = title.or_else(|| Player::playing_name(&self.app.playback.get(), !artist, id));
        title = title.or_else(|| {
            let song = items.iter().find(|item| id_text(&item[own]) == id);
            song.and_then(|song| words(song, &[name])).map(str::to_owned)
        });
        self.collection_title.replace(title.clone());
        let title = title
            .unwrap_or_else(|| if artist { tr("歌手", "Artists") } else { tr("專輯", "Albums") }.to_owned());
        let credit = data.artist_id.clone().filter(|_| !artist).map(|id| {
            let name = data.artist.clone();
            let label = name.clone().unwrap_or_else(|| tr("前往歌手", "Go to artist").into());
            let page = self.clone();
            let open = move |_| {
                page.go(Entry::titled(Route::Artist { id: id.clone() }, name.clone()), "artist");
            };
            view! {
                <button type="button" aria-label=label.clone() data-focus-key="artist" on:click=open>
                    {label.clone()}</button>
            }
        });
        let cover = if artist {
            self.owner.as_deref().and_then(|owner| self.app.library.artist_artwork(owner, id))
        } else {
            let first = items.first().and_then(|item| words(item, &["cover"])).map(str::to_owned);
            data.cover.clone().or(first)
        };
        view! {
            <div class=if artist { "b-hero" } else { "b-album" }>
                {crate::artwork::art(cover.as_deref().unwrap_or_default(), None)}
                <div><h3>{title}</h3>{credit}</div>
            </div>
        }
        .into_any()
    }

    // An artist's albums

    /// The albums live on their own. They never redraw the songs or take back a notice.
    fn load_albums(self: &Rc<Self>) {
        let Route::Artist { id } = self.route() else { return };
        self.show_albums(Albums::Loading);
        let (page, signal) = (self.clone(), self.signal());
        leptos::task::spawn_local(async move {
            let catalog = page.app.catalog.borrow().clone();
            let data = catalog.albums(&id, signal.clone()).await;
            if !page.current() || signal.aborted() {
                return;
            }
            let Ok(data) = data else { return page.show_albums(Albums::Failed) };
            page.show_albums(Albums::Ready(Rc::new(data)));
            let still = page.awaiting_album.borrow().as_ref().is_some_and(|(focused, scroll)| {
                let same = focused
                    .as_ref()
                    .map_or_else(|| crate::dom::active_element().is_none(), |el| is_active(el));
                same && *scroll == page.root.scroll_top()
            });
            let key = page.entry.focus_key.borrow().clone();
            if still && key.is_some_and(|key| page.target(&key).is_some()) {
                page.restore();
            }
        });
    }

    fn show_albums(self: &Rc<Self>, state: Albums) {
        let (name, notice) = match &state {
            Albums::Loading => ("loading", tr("正在載入專輯…", "Loading albums…")),
            Albums::Failed => {
                ("error", tr("無法載入專輯，請稍後再試。", "Could not load albums. Try again later."))
            }
            Albums::Ready(data) if data.items.is_empty() => ("empty", tr("目前沒有專輯。", "No albums yet.")),
            Albums::Ready(_) => ("ready", ""),
        };
        self.discography.set(Some(name));
        let page = self.clone();
        let busy = matches!(state, Albums::Loading);
        let content = move || {
            let rows = match &state {
                Albums::Loading => ().into_any(),
                Albums::Failed => {
                    let (page, signal, pressed) = (page.clone(), page.signal(), Cell::new(false));
                    let retry = move |_| {
                        if page.current() && !signal.aborted() && !pressed.replace(true) {
                            page.load_albums();
                        }
                    };
                    view! { <button type="button" aria-label={tr("重試專輯", "Retry albums")} on:click=retry>{tr("重試專輯", "Retry albums")}</button> }
                        .into_any()
                }
                Albums::Ready(data) => {
                    data.items.iter().map(|album| page.link(album, "album", None)).collect_view().into_any()
                }
            };
            view! {
                <h3>{tr("專輯", "Albums")}</h3>
                <p class="b-status" role="status" aria-busy=busy.to_string()>{notice}</p>
                {rows}
            }
        };
        if let Some(albums) = self.parts.borrow().as_ref().and_then(|parts| parts.albums.as_ref()) {
            albums.show(content);
        }
    }

    // Stations from the playing song

    fn update_seeds(self: &Rc<Self>, s: &Snapshot) {
        let track = s.track.as_ref();
        let read = |field: fn(&remote_core::contract::Track) -> Option<String>| track.and_then(field);
        let seed: Seed = [
            s.source.clone(),
            s.target.clone(),
            read(|t| Some(t.id.clone())),
            read(|t| t.artist_id.clone()),
            read(|t| t.title.clone()),
            read(|t| t.artist.clone()),
        ];
        if self.seed.borrow().as_ref() == Some(&seed) {
            return;
        }
        let shown =
            self.current() && s.source.as_deref() == Some("tidal") && s.target.is_some() && track.is_some();
        let song = json!({"id": seed[2], "artistId": seed[3], "title": seed[4], "artist": seed[5]});
        self.seed.replace(Some(seed));
        let any = [&song["id"], &song["artistId"]].into_iter().any(numeric_id);
        let page = self.clone();
        if let Some(parts) = &*self.parts.borrow() {
            if shown && any && self.app.catalog.borrow().radio_enabled() {
                parts
                    .seeds
                    .show(move || view! { <div class="b-seeds">{page.radio_links(&song, None, true)}</div> });
            } else {
                parts.seeds.clear();
            }
        }
    }

    // The search page

    fn search_field(self: &Rc<Self>) -> impl IntoView {
        let on = |run: fn(&Rc<Self>)| {
            let page = self.clone();
            move || run(&page)
        };
        let (start, end) = (on(Self::composition_start), on(Self::composition_end));
        let (change, submit, clear) = (on(Self::search_changed), on(Self::submit), on(Self::clear_search));
        let query = self.entry.query.borrow().clone();
        view! {
            <div class="b-search">
                <span class="b-lens" aria-hidden="true"></span>
                <input type="search" placeholder={tr("搜尋歌曲或歌單", "Search tracks or playlists")} aria-label={tr("搜尋歌曲或歌單", "Search tracks or playlists")} value=query
                    on:compositionstart=move |_| start() on:compositionend=move |_| end()
                    on:input=move |event| {
                        let composing = event.dyn_ref::<web_sys::InputEvent>().is_some_and(|e| e.is_composing());
                        if !composing { change() }
                    }
                    on:keydown=move |event| if event.key() == "Enter" && !event.is_composing() { submit() }/>
                <button type="button" aria-label={tr("清空搜尋", "Clear search")} on:click=move |_| clear()></button>
            </div>
        }
    }

    fn input(&self) -> HtmlInputElement {
        find(&self.root, ".b-search input")
    }

    fn start_search(self: &Rc<Self>) {
        if trim(&self.input().value()).is_empty() {
            self.search_changed();
        } else {
            self.submit();
        }
    }

    fn composition_start(self: &Rc<Self>) {
        self.composing.set(true);
        self.sent.take();
        self.cancel();
    }

    fn composition_end(self: &Rc<Self>) {
        self.composing.set(false);
        self.search_changed();
    }

    fn clear_search(self: &Rc<Self>) {
        self.composing.set(false);
        self.input().set_value("");
        self.search_changed();
        let _ = self.input().focus();
    }

    fn submit(self: &Rc<Self>) {
        let value = self.input().value();
        let query = trim(&value).to_owned();
        if self.composing.get() || query.is_empty() || self.sent.borrow().as_ref() == Some(&query) {
            return;
        }
        self.sent.replace(Some(query));
        self.entry.query.replace(value);
        self.load(0);
    }

    fn search_changed(self: &Rc<Self>) {
        if self.composing.get() {
            return;
        }
        let value = self.input().value();
        let query = trim(&value).to_owned();
        self.entry.query.replace(value);
        if self.sent.borrow().as_ref() == Some(&query) {
            return;
        }
        self.cancel();
        self.sent.take();
        self.title.set(tr("搜尋", "Search"));
        self.entry.filter.take();
        self.entry.focus_key.take();
        self.entry.scroll_top.set(0);
        if !query.is_empty() {
            let page = Rc::downgrade(self);
            let submit = move || {
                if let Some(page) = page.upgrade().filter(|page| !page.disposed.get()) {
                    page.submit();
                }
            };
            self.timer.replace(Some(self.app.host.timer(300, false, Rc::new(submit))));
        }
    }

    pub fn context(&self) -> Option<(ContextKind, String)> {
        Some(match self.route() {
            Route::Album { id } => (ContextKind::Album, id),
            Route::Artist { id } => (ContextKind::Artist, id),
            Route::Playlist { id, library } => {
                // A local key may hold anything. The queue only needs to know the kind.
                let plain = id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'-'));
                (ContextKind::Playlist, if library && !plain { "playlist".into() } else { id })
            }
            Route::Mix { id } => (ContextKind::Mix, id),
            Route::TrackRadio { id } => (ContextKind::TrackRadio, id),
            Route::ArtistRadio { id } => (ContextKind::ArtistRadio, id),
            _ => return None,
        })
    }
}
