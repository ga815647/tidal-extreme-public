//! The shell: one login, one player, and a short history of pages.

use crate::browse::{self, Search};
use crate::dom::Motion;
use crate::dom::{
    active_element, enter, find, find_all, focus, listen, prefers_reduced_motion, try_find, Listener,
};
use crate::hearts::Notice;
use crate::host::BrowserHost;
use crate::player::Player;
use crate::settings::Settings;
use crate::{queue, warning};
use futures::future::FutureExt;
use js_sys::Reflect;
use leptos::prelude::*;
use remote_core::catalog::{Catalog, Route, Shelves};
use remote_core::contract::{IntentError, PendingTarget, Phase, Snapshot};
use remote_core::favorites::{Favorites, Heart};
use remote_core::io::Host;
use remote_core::json::text;
use remote_core::language::tr;
use remote_core::library::{HostState, Invalidation, Kind, Library};
use remote_core::listen::Subscription;
use remote_core::nuc_cache::{NucCatalog, Shelf};
use remote_core::playback::Playback;
use remote_core::queue::{Intent, Queue};
use serde_json::Value;
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use wasm_bindgen::prelude::*;
use wasm_bindgen::JsCast;
use web_sys::{HtmlDialogElement, HtmlElement, KeyboardEvent, PopStateEvent};

/// Static markup only. Everything the host sends is added as text.
const SHELL: &str = r#"
<header class="bar">
  <div class="wordmark"><svg width="32" height="24" viewBox="0 0 36 26" aria-hidden="true">
    <path fill="currentColor" d="M7 2H36L31 7H4ZM4 10H30L25 15H1ZM2 18H24L19 23H0Z"/></svg>EXTREME</div>
  <button type="button" class="library-required" hidden>核對收藏以播放</button>
  <div class="settings"></div>
</header>
<div class="library-warning" role="status" hidden></div>
<nav aria-label="探索音樂">
  <button data-nav="radio"><svg viewBox="0 0 24 24" aria-hidden="true">
    <circle cx="12" cy="12" r="2"/><path d="M8 7a7 7 0 0 0 0 10M16 7a7 7 0 0 1 0 10M5 4a11 11 0 0 0 0 16M19 4a11 11 0 0 1 0 16"/></svg>Radio</button>
  <button data-nav="search"><svg viewBox="0 0 24 24" aria-hidden="true">
    <circle cx="10" cy="10" r="7"/><path d="m15 15 6 6"/></svg>搜尋</button>
  <button data-nav="genre"><svg viewBox="0 0 24 24" aria-hidden="true">
    <path d="M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z"/></svg>曲風</button>
  <button data-nav="collection" aria-label="我的收藏"><svg viewBox="0 0 24 24" aria-hidden="true">
    <path d="M12 20.5 3.7 12a5.5 5.5 0 0 1 7.8-7.8l.5.5.5-.5a5.5 5.5 0 0 1 7.8 7.8Z"/></svg>收藏</button>
</nav>
<main tabindex="-1" hidden></main>
<div class="player"></div>"#;

/// One step of the history, with what the listener left there.
#[derive(Clone)]
pub struct Entry {
    pub route: RefCell<Route>,
    pub title: Option<String>,
    pub query: RefCell<String>,
    pub filter: RefCell<Option<String>>,
    pub focus_key: RefCell<Option<String>>,
    pub scroll_top: Cell<i32>,
    /// The Collection's own search, shared by its pages.
    pub search: RefCell<Option<Search>>,
    /// The Collection shelf a detail was opened from.
    pub shelf: Option<Shelf>,
    /// Ask the host for the genre index again.
    pub refresh: bool,
}

impl Entry {
    pub fn new(route: Route) -> Self {
        Self {
            route: RefCell::new(route),
            title: None,
            query: RefCell::default(),
            filter: RefCell::default(),
            focus_key: RefCell::default(),
            scroll_top: Cell::new(0),
            search: RefCell::default(),
            shelf: None,
            refresh: false,
        }
    }

    pub fn titled(route: Route, title: Option<String>) -> Self {
        Self { title: title.filter(|title| !title.is_empty()), ..Self::new(route) }
    }

    pub fn view(&self) -> &'static str {
        match &*self.route.borrow() {
            Route::Now => "now",
            Route::Queue => "queue",
            Route::Radio => "radio",
            Route::Search => "search",
            Route::Genres | Route::Genre { .. } => "genre",
            Route::Collection { .. } => "collection",
            Route::Album { .. } => "album",
            Route::Artist { .. } => "artist",
            Route::Playlist { .. } => "playlist",
            Route::Mix { .. } => "mix",
            Route::TrackRadio { .. } => "trackRadio",
            Route::ArtistRadio { .. } => "artistRadio",
        }
    }

    fn now(&self) -> bool {
        *self.route.borrow() == Route::Now
    }

    fn collection(&self) -> bool {
        matches!(*self.route.borrow(), Route::Collection { .. })
    }

    fn own_playlist(&self) -> bool {
        matches!(*self.route.borrow(), Route::Playlist { library: true, .. })
    }

    /// The tab a route belongs to, in the order of the bar.
    fn tab(&self) -> Option<usize> {
        match &*self.route.borrow() {
            Route::Radio => Some(0),
            Route::Search => Some(1),
            Route::Genres => Some(2),
            Route::Collection { .. } => Some(3),
            _ => None,
        }
    }
}

/// A page in the main area. `leave` keeps its place in the history before it goes.
pub struct Page {
    pub leave: Box<dyn FnOnce()>,
}

impl Page {
    /// Open a page whose state is its own, whatever opened it.
    fn open(mount: impl FnOnce() -> Page) -> Page {
        let owner = crate::dom::root();
        let page = owner.with(mount);
        let leave = move || {
            (page.leave)();
            drop(owner);
        };
        Page { leave: Box::new(leave) }
    }
}

#[derive(Default)]
struct History {
    generation: String,
    stack: Vec<Rc<Entry>>,
    index: usize,
}

/// What the queue page last knew of the playing row.
#[derive(Default, PartialEq)]
struct Cursor {
    preparing: Option<String>,
    empty: bool,
    target: Option<String>,
    index: Option<u64>,
    version: Option<String>,
}

pub struct App {
    pub host: Rc<BrowserHost>,
    pub root: HtmlElement,
    pub main: HtmlElement,
    pub panel: HtmlElement,
    pub playback: Playback,
    pub catalog: RefCell<Catalog>,
    pub library: Library,
    pub favorites: Favorites,
    pub queue: RefCell<Queue>,
    nuc: NucCatalog,
    state: Rc<RefCell<HostState>>,
    login: RefCell<(Option<String>, bool)>,
    history: RefCell<History>,
    page: RefCell<Option<Page>>,
    return_focus: RefCell<Option<HtmlElement>>,
    motion: RefCell<Vec<Motion>>,
    cursor: RefCell<Cursor>,
    resuming_queue: Cell<bool>,
    player: RefCell<Option<Rc<Player>>>,
    settings: RefCell<Option<Rc<Settings>>>,
    _notice: Notice,
    held: RefCell<(Vec<Listener>, Vec<Subscription>, Option<warning::Warning>)>,
    disposed: Cell<bool>,
    this: Weak<App>,
}

fn history() -> web_sys::History {
    window().history().expect("a history")
}

fn queue_empty(s: &Snapshot) -> bool {
    s.tidal() && s.phase == Phase::Idle && s.queue_length == Some(0) && s.pending.is_none()
}

fn queue_target(s: &Snapshot) -> Option<String> {
    if !s.tidal() || s.phase == Phase::Confirming {
        return None;
    }
    s.target.clone().or_else(|| match &s.pending_target {
        PendingTarget::Target(target) if s.pending.is_some() => Some(target.clone()),
        _ => None,
    })
}

impl App {
    pub fn start(root: HtmlElement) -> Rc<Self> {
        if remote_core::language::english() {
            let markup = SHELL
                .replace("核對收藏以播放", "Check collection")
                .replace("探索音樂", "Explore music")
                .replace("我的收藏", "My collection")
                .replace("搜尋", "Search")
                .replace("曲風", "Genres")
                .replace("收藏", "Collection");
            root.set_inner_html(&markup);
        } else {
            root.set_inner_html(SHELL);
        }
        let host = BrowserHost::new();
        let warning = warning::show(&host, &root);
        let app = Rc::new_cyclic(|this: &Weak<App>| {
            let state = Rc::new(RefCell::new(HostState::default()));
            let nuc = NucCatalog::new(host.clone(), {
                let this = this.clone();
                Rc::new(move || {
                    let Some(this) = this.upgrade() else { return };
                    this.changed();
                    drop(this.playback.refresh());
                })
            });
            let library = {
                let (state, this) = (state.clone(), this.clone());
                let invalidate = move |event| {
                    let Some(this) = this.upgrade() else { return };
                    this.invalidated(event);
                };
                Library::new(host.clone(), Rc::new(move || state.borrow().clone()), Rc::new(invalidate))
            };
            let notice = Notice::new(host.clone(), &root);
            let favorites = {
                let (nuc, this, tell) = (nuc.clone(), this.clone(), notice.teller());
                let retire = move |kind| {
                    let Some(this) = this.upgrade() else { return };
                    this.nuc
                        .invalidate(if kind == Heart::Track { Shelf::Songs } else { Shelf::Albums }, None);
                    if this.entry().collection() {
                        this.render(None, false);
                    }
                };
                let account = Rc::new(move || nuc.account());
                Favorites::new(host.clone(), account, Some(library.clone()), Rc::new(retire), tell)
            };
            let playback = {
                let (queue, status) = (this.clone(), this.clone());
                let on_queue = move |version| {
                    let Some(queue) = queue.upgrade() else { return };
                    let current = queue.queue.borrow().clone();
                    current.on_queue_change(version);
                };
                let on_status = move |body: &Value| {
                    let Some(status) = status.upgrade() else { return };
                    status.observed(body);
                };
                Playback::new(host.clone(), Rc::new(on_queue), Rc::new(on_status))
            };
            Self {
                main: find(&root, "main"),
                panel: find(&root, ".player"),
                catalog: RefCell::new(Catalog::new(nuc.clone(), Some(Rc::new(library.clone())))),
                queue: RefCell::new(Self::new_queue(&host, &playback, &library, this)),
                host,
                root,
                playback,
                library,
                favorites,
                nuc,
                state,
                login: RefCell::default(),
                history: RefCell::default(),
                page: RefCell::default(),
                return_focus: RefCell::default(),
                motion: RefCell::default(),
                cursor: RefCell::default(),
                resuming_queue: Cell::new(false),
                player: RefCell::default(),
                settings: RefCell::default(),
                _notice: notice,
                held: RefCell::new((Vec::new(), Vec::new(), warning)),
                disposed: Cell::new(false),
                this: this.clone(),
            }
        });
        app.open();
        app
    }

    fn rc(&self) -> Rc<Self> {
        self.this.upgrade().expect("a running app")
    }

    fn new_queue(host: &Rc<BrowserHost>, playback: &Playback, library: &Library, this: &Weak<App>) -> Queue {
        let (current, library, this) = (playback.clone(), library.clone(), this.clone());
        let foreground = move || {
            let app = this.upgrade().filter(|app| !app.disposed.get())?;
            let account = app.login.borrow().0.clone();
            let same = account.is_some() && account == app.nuc.account() && library.can_play();
            same.then(|| current.get())
        };
        let playback = playback.clone();
        let on_change = move || {
            let read = playback.refresh();
            async move {
                let _ = read.await;
            }
            .boxed_local()
        };
        Queue::new(host.clone(), Rc::new(foreground), Rc::new(on_change))
    }

    pub fn state(&self) -> HostState {
        self.state.borrow().clone()
    }

    pub fn entry(&self) -> Rc<Entry> {
        let history = self.history.borrow();
        history.stack.get(history.index).cloned().unwrap_or_else(|| Rc::new(Entry::new(Route::Now)))
    }

    fn open(self: &Rc<Self>) {
        self.player.replace(Some(Player::mount(self)));
        self.settings.replace(Some(Settings::mount(self)));
        let gear: HtmlElement = find(&self.root, ".ns-gear");
        let _ = gear.set_attribute("data-nav", "settings");
        let _ = find::<HtmlElement>(&self.root, ".ns-dialog").set_attribute("data-view", "settings");
        let (doc, win) = (document(), window());
        let on = |target: &web_sys::EventTarget, kind, run: fn(&Rc<App>, web_sys::Event)| {
            let app = Rc::downgrade(self);
            listen(target, kind, move |event| {
                if let Some(app) = app.upgrade().filter(|app| !app.disposed.get()) {
                    run(&app, event);
                }
            })
        };
        let dialog: HtmlDialogElement = find(&doc.body().expect("a body"), "#srovaVolumeSafetyModal");
        let listeners = vec![
            on(&dialog, "cancel", |_, event| event.prevent_default()),
            on(&doc, "keydown", Self::key),
            on(&doc, "visibilitychange", |app, _| app.visibility()),
            on(&win, "online", |app, _| app.playback.network_online()),
            on(&win, "popstate", |app, event| app.popped(&event)),
            on(&find::<HtmlElement>(&self.root, "nav"), "click", |app, event| {
                let tab = crate::dom::closest::<HtmlElement>(&event, "button");
                let route = match tab.and_then(|tab| tab.get_attribute("data-nav")).as_deref() {
                    Some("radio") => Route::Radio,
                    Some("search") => Route::Search,
                    Some("genre") => Route::Genres,
                    Some("collection") => Route::Collection { shelf: Shelf::Songs },
                    _ => return,
                };
                app.navigate(Entry::new(route));
            }),
            on(&find::<HtmlElement>(&self.root, ".library-required"), "click", |app, _| app.open_settings()),
        ];
        let app = Rc::downgrade(self);
        let cursor = self.playback.subscribe(Rc::new(move |s| {
            if let Some(app) = app.upgrade() {
                app.follow_queue(s);
            }
        }));
        {
            let mut held = self.held.borrow_mut();
            held.0 = listeners;
            held.1 = vec![cursor];
        }
        self.reset();
        self.playback.set_visible(!self.host.hidden());
        self.playback.start();
    }

    pub fn open_settings(&self) {
        find::<HtmlElement>(&self.root, ".ns-gear").click();
    }

    /// Leave for good. Everything the page still waits for is cancelled.
    pub fn dispose(&self) {
        if self.disposed.replace(true) {
            return;
        }
        for animation in self.motion.take() {
            animation.cancel();
        }
        self.host.dispose();
        self.leave_page();
        let (listeners, subscriptions, warning) = std::mem::take(&mut *self.held.borrow_mut());
        drop((listeners, subscriptions, warning));
        if let Some(player) = self.player.take() {
            player.dispose();
        }
        if let Some(settings) = self.settings.take() {
            settings.dispose();
        }
        self.favorites.observe(false, false);
        self.library.dispose();
        self.nuc.dispose();
        let queue = self.queue.borrow().clone();
        queue.dispose();
        self.playback.stop();
    }

    // Login and library

    fn observed(&self, body: &Value) {
        let reset = self.nuc.observe(body);
        if !body["session_settings"].is_null() || body["logged_in"] == false {
            let name = |key: &str| text(&body[key]);
            let warning = body["library_warning"].as_str().unwrap_or_default().to_owned();
            self.state.replace(HostState {
                enabled: body["session_settings"] == 1,
                logged: Some(body["logged_in"] == true),
                account: name("tidal_library_account"),
                epoch: self.playback.get().version.map(|v| v.epoch),
                session_host: body["session_host"] == true,
                library_status: name("library_status"),
                library_owner: name("library_owner"),
                can_start: body["library_can_start"] == true,
                account_sync: name("account_sync"),
                logout_failed: body["logout_failed"] == true,
                warning: warning.clone(),
            });
            self.show_warning(&warning);
            self.library.observe();
            self.admission();
            let state = self.state();
            self.favorites.observe(state.enabled && state.logged_in() && self.library.can_play(), false);
        }
        if reset {
            self.changed();
        }
    }

    fn show_warning(&self, message: &str) {
        self.state.borrow_mut().warning = message.to_owned();
        for output in find_all(&self.root, ".library-warning") {
            if output.text_content().as_deref() != Some(message) {
                output.set_text_content(Some(message));
            }
            output.set_hidden(message.is_empty());
        }
    }

    fn admission(&self) {
        let blocked = self.state().logged_in() && !self.library.can_play();
        find::<HtmlElement>(&self.root, ".library-required").set_hidden(!blocked);
        self.panel.set_inert(blocked);
    }

    /// Replace each visit to a deleted playlist by the page before it, also after Back.
    /// True if that page is the one on the screen.
    fn retire_playlist(&self, id: &str, own: bool) -> bool {
        let mut history = self.history.borrow_mut();
        let before = history.stack.get(history.index).cloned();
        for i in 1..history.stack.len() {
            let gone = matches!(&*history.stack[i].route.borrow(),
                Route::Playlist { id: shown, library } if *library == own && shown == id);
            if gone {
                history.stack[i] = Rc::new((*history.stack[i - 1]).clone());
            }
        }
        let after = history.stack.get(history.index);
        !before.iter().zip(after).all(|(before, after)| Rc::ptr_eq(before, after))
    }

    fn invalidated(&self, event: Invalidation) {
        let Invalidation { kind, info, change } = event;
        match kind {
            Kind::Deleted => {
                let deleted = info.as_ref().and_then(|info| text(&info["deleted_playlist_id"]));
                self.nuc.invalidate(Shelf::Playlists, deleted.as_deref());
                if deleted.as_deref().is_some_and(|id| self.retire_playlist(id, false)) {
                    let _ = history().back();
                    return;
                }
                // The listener may have moved on before the reply.
                let entry = self.entry();
                let route = entry.route.borrow().clone();
                let searching = route == Route::Search && !entry.query.borrow().is_empty();
                let unnamed = deleted.is_none() && matches!(route, Route::Playlist { library: false, .. });
                if searching || unnamed {
                    self.render(None, false);
                }
                return;
            }
            Kind::Logout => {
                // Retire this account at once, even if the next status read fails.
                self.state.replace(HostState::default());
                self.nuc.observe(&serde_json::json!({"logged_in": false}));
                self.favorites.observe(false, false);
                self.admission();
                self.changed();
                return;
            }
            _ => {}
        }
        self.admission();
        let playlist = change.as_ref().is_some_and(|change| change["type"] == "playlist");
        if let Some(info) = &info {
            if let Some(warning) = info["warning"].as_str() {
                self.show_warning(warning);
            }
        }
        match (&info, &change) {
            (Some(info), _) if info["collection"].is_object() => {
                self.favorites.sync(info["account"].as_str().unwrap_or_default(), &info["collection"]);
            }
            (_, Some(change)) if !playlist => {
                if let Some(kind) = Heart::read(&change["type"]) {
                    let id = change["id"].as_str().unwrap_or_default();
                    self.favorites.acknowledge(kind, id, change["favorite"] == true);
                }
            }
            _ => {}
        }
        if kind == Kind::Mode && info.as_ref().is_none_or(|info| info["pending_mode"].is_null()) {
            self.favorites.observe(self.state().logged_in() && self.library.can_play(), true);
        }
        let removed = change.as_ref().filter(|_| kind == Kind::Edit && playlist);
        if let Some(change) = removed.filter(|c| matches!(c["op"].as_str(), Some("delete" | "unfollow"))) {
            if self.retire_playlist(change["key"].as_str().unwrap_or_default(), true) {
                let _ = history().back();
                return;
            }
            if info.is_none() {
                return;
            }
        }
        // Keep a detail whose removal is running until its own reply arrives.
        let entry = self.entry();
        let route = entry.route.borrow().clone();
        if let (Route::Playlist { id, library: true }, Kind::Edit, Some(info)) = (&route, kind, &info) {
            let lists = info["collection"]["playlists"].as_array();
            let gone = lists.is_some_and(|lists| !lists.iter().any(|p| p["key"] == id.as_str()));
            if self.library.removing(id) && info["collection_complete"] == true && gone {
                return;
            }
        }
        if matches!(kind, Kind::Edit | Kind::Mode) && (entry.collection() || entry.own_playlist()) {
            self.render(None, false);
        }
    }

    // History and pages

    /// The history itself carries no account, query, song or title. An entry of another
    /// account cannot reopen a page or bring back its data.
    fn reset(&self) {
        self.login.replace((self.nuc.account(), self.nuc.radio_visible()));
        self.catalog.replace(Catalog::new(self.nuc.clone(), Some(Rc::new(self.library.clone()))));
        let mut random = [0u8; 16];
        if let Ok(crypto) = window().crypto() {
            let _ = crypto.get_random_values_with_u8_array(&mut random);
        }
        let generation = random.map(|byte| format!("{byte:02x}")).concat();
        self.history.replace(History { generation, stack: vec![Rc::new(Entry::new(Route::Now))], index: 0 });
        self.return_focus.take();
        let _ = history().replace_state(&self.place(), "");
        self.render(None, false);
    }

    fn place(&self) -> JsValue {
        let place = js_sys::Object::new();
        let history = self.history.borrow();
        let _ = Reflect::set(&place, &"generation".into(), &JsValue::from_str(&history.generation));
        let _ = Reflect::set(&place, &"index".into(), &(history.index as u32).into());
        place.into()
    }

    /// Start over if the login or its radio changed. True if so.
    pub fn changed(&self) -> bool {
        if self.disposed.get() || *self.login.borrow() == (self.nuc.account(), self.nuc.radio_visible()) {
            return false;
        }
        let queue = Self::new_queue(&self.host, &self.playback, &self.library, &self.this);
        let old = self.queue.replace(queue);
        old.dispose();
        self.reset();
        true
    }

    pub fn back(&self) {
        if !self.disposed.get() && !self.changed() && self.history.borrow().index > 0 {
            let _ = history().back();
        }
    }

    pub fn navigate(&self, mut entry: Entry) {
        if self.disposed.get() || self.changed() {
            return;
        }
        let previous = self.entry();
        let route = entry.route.borrow().clone();
        let detail = matches!(
            route,
            Route::Genre { .. }
                | Route::Album { .. }
                | Route::Artist { .. }
                | Route::Playlist { .. }
                | Route::Mix { .. }
                | Route::TrackRadio { .. }
                | Route::ArtistRadio { .. }
        );
        let same = std::mem::discriminant(&route) == std::mem::discriminant(&*previous.route.borrow());
        if same && !detail && !entry.refresh && entry.search.borrow().is_none() {
            return;
        }
        if let (true, Some(shelf)) = (entry.collection(), previous.shelf) {
            // The Collection tab returns to the shelf the detail came from, as Back does.
            let (steps, searching) = {
                let history = self.history.borrow();
                let at = (0..history.index).rev().find(|&i| history.stack[i].shelf.is_none()).unwrap_or(0);
                let searching = history.stack[at].search.borrow().is_some();
                (at as i32 - history.index as i32, searching)
            };
            if searching {
                let _ = history().go_with_delta(steps);
                return;
            }
            entry.route = RefCell::new(Route::Collection { shelf });
        }
        let refresh = entry.refresh;
        let entry = Rc::new(entry);
        if refresh {
            let mut history = self.history.borrow_mut();
            let index = history.index;
            history.stack[index] = entry;
        } else {
            if previous.now() {
                self.return_focus.replace(active_element());
            }
            {
                let mut history = self.history.borrow_mut();
                history.index += 1;
                let index = history.index;
                history.stack.truncate(index);
                history.stack.push(entry);
            }
            let _ = history().push_state(&self.place(), "");
        }
        self.render((!refresh).then_some(&previous), false);
    }

    fn popped(&self, event: &web_sys::Event) {
        if self.changed() {
            return;
        }
        if let Some(open) = try_find::<HtmlDialogElement>(&self.root, "dialog[open]") {
            open.close();
        }
        let state = event.dyn_ref::<PopStateEvent>().map(PopStateEvent::state).unwrap_or_default();
        let field = |key: &str| Reflect::get(&state, &key.into()).unwrap_or_default();
        let (prior, reverse) = {
            let mut history = self.history.borrow_mut();
            let known = field("generation").as_string().as_ref() == Some(&history.generation);
            let index =
                field("index").as_f64().map(|i| i as usize).filter(|&i| known && i < history.stack.len());
            let prior = history.stack[history.index].clone();
            let reverse = index.unwrap_or(0) < history.index;
            history.index = index.unwrap_or(0);
            let shown = index.map(|_| prior);
            (shown, reverse)
        };
        self.render(prior.as_ref(), reverse);
    }

    fn leave_page(&self) {
        let page = self.page.take();
        if let Some(page) = page {
            (page.leave)();
        }
    }

    /// Animate only the arriving page. The one that leaves is gone at once, with its data.
    fn animate(&self, previous: Option<&Rc<Entry>>, entry: &Entry, reverse: bool) {
        for animation in self.motion.take() {
            animation.cancel();
        }
        let Some(previous) = previous else { return };
        if (entry.collection() && previous.collection()) || self.host.hidden() || prefers_reduced_motion() {
            return;
        }
        let part = |css: &str| find::<HtmlElement>(&self.root, css);
        let motion = match (previous.now(), entry.now()) {
            (true, true) => return,
            // Keep the transport, the radio links and the tabs where the finger is.
            (_, true) => vec![
                enter(&part(".np-cover"), "translateY(48px)", 0.3, 255.0),
                enter(&part(".np-line"), "translateY(15px)", 0.3, 220.0),
                enter(&part(".np-lyrics"), "translateY(35px)", 0.3, 235.0),
            ],
            (true, _) => vec![
                enter(&part(".np-summary"), "translateY(-22px)", 0.3, 220.0),
                enter(&self.main, "none", 0.3, 175.0),
            ],
            _ => {
                let back = previous.tab().zip(entry.tab()).map_or(reverse, |(from, to)| to < from);
                let width = window().inner_width().ok().and_then(|w| w.as_f64()).unwrap_or(0.0);
                let step = (width * 0.025).min(16.0) * if back { -1.0 } else { 1.0 };
                vec![enter(&self.main, &format!("translateX({step}px)"), 0.3, 185.0)]
            }
        };
        self.motion.replace(motion);
    }

    fn render(&self, previous: Option<&Rc<Entry>>, reverse: bool) {
        self.leave_page();
        self.main.set_text_content(None);
        let entry = self.entry();
        let ended = entry.search.borrow().as_ref().is_some_and(|search| search.scope.aborted());
        if ended {
            entry.search.take();
        }
        let from_elsewhere = previous.is_some_and(|p| !p.collection() && p.shelf.is_none());
        if entry.collection() && from_elsewhere && self.library.enabled() {
            drop(self.library.enter_collection());
        }
        let now = entry.now();
        let _ = self.root.class_list().toggle_with_force("browsing", !now);
        self.main.set_hidden(now);
        let _ = self.panel.toggle_attribute_with_force("data-mini", !now);
        self.animate(previous, &entry, reverse);
        let close: HtmlElement = find(&self.root, ".ns-close");
        if now {
            let _ = close.set_attribute("data-control", "now");
        } else {
            let _ = close.remove_attribute("data-control");
        }
        let view = entry.view();
        for tab in find_all(&self.root, "nav button") {
            let selected = tab.get_attribute("data-nav").as_deref() == Some(view);
            let _ = tab.set_attribute("aria-pressed", if selected { "true" } else { "false" });
        }
        let player = self.player.borrow().clone();
        if let Some(player) = player {
            player.place_changed();
        }
        if now {
            let _ = self.main.remove_attribute("data-view");
            let opener = self.return_focus.borrow().clone();
            if let Some(opener) = opener {
                focus(&opener);
            }
            return;
        }
        let _ = self.main.set_attribute("data-view", view);
        self.main.set_scroll_top(0);
        focus(&self.main);
        let route = entry.route.borrow().clone();
        let own = self.library.enabled() && (entry.collection() || entry.own_playlist());
        let notice = |text: &str| {
            let note = document().create_element("p").expect("a paragraph");
            let _ = note.set_attribute("role", "status");
            note.set_text_content(Some(text));
            let _ = self.main.append_child(&note);
        };
        let page = if route == Route::Queue {
            let live = self.playback.get();
            if queue_target(&live).is_none() {
                if queue_empty(&live) {
                    return notice(tr("佇列還沒有歌曲。", "Your queue is empty."));
                }
                return notice(tr(
                    "目前無法確認 TIDAL 佇列，請稍後重新開啟。",
                    "Could not verify the TIDAL queue. Reopen it later.",
                ));
            }
            Page::open(|| queue::mount(&self.rc()))
        } else if self.login.borrow().0.is_none() && !own {
            return notice(tr(
                "尚未確認 NUC 的 TIDAL 登入，請確認主機的帳號狀態。",
                "Check the TIDAL sign-in on the NUC.",
            ));
        } else {
            Page::open(|| browse::mount(&self.rc(), &entry))
        };
        self.page.replace(Some(page));
        if route == Route::Search && entry.query.borrow().is_empty() {
            let _ = find::<HtmlElement>(&self.main, "input").focus();
        }
    }

    // Events

    /// Handle one step back before the player's own Escape.
    fn key(self: &Rc<Self>, event: web_sys::Event) {
        let Some(key) = event.dyn_ref::<KeyboardEvent>().map(KeyboardEvent::key) else { return };
        let dialog = try_find::<HtmlElement>(&self.root, "dialog[open]").is_some();
        if key == "Escape" && !event.default_prevented() && !self.main.hidden() && !dialog {
            event.prevent_default();
            self.back();
        }
        let player = self.player.borrow().clone();
        if let Some(player) = player {
            player.document_key(&event);
        }
    }

    fn visibility(&self) {
        let hidden = self.host.hidden();
        if !hidden {
            self.changed();
        }
        self.resuming_queue.set(!hidden && *self.entry().route.borrow() == Route::Queue);
        self.playback.set_visible(!hidden);
        let player = self.player.borrow().clone();
        if let Some(player) = player {
            player.visibility();
        }
    }

    /// Another phone's jump can arrive as a change of status, without a change of queue.
    fn follow_queue(&self, s: &Snapshot) {
        let next = Cursor {
            preparing: match &s.pending_target {
                PendingTarget::Target(target) => Some(target.clone()),
                _ => None,
            },
            empty: queue_empty(s),
            target: queue_target(s),
            index: s.queue_index,
            version: s.queue_version.clone(),
        };
        // While resuming, the target can be withheld without a notification. A queue
        // opened then shows nothing until the host is ready.
        let shows_queue = *self.entry().route.borrow() == Route::Queue;
        let remount = shows_queue
            && (self.page.borrow().is_some() != next.target.is_some()
                || (next.target.is_none() && self.cursor.borrow().empty != next.empty));
        let queue = self.queue.borrow().clone();
        // A selection can keep its target while it is prepared and committed. Neither
        // the song nor the target names the row.
        if !remount && next == *self.cursor.borrow() {
            // The queue may have been drawn without its menus before the same target
            // was confirmed. A read still running draws itself.
            if self.resuming_queue.get() && next.target.is_some() {
                self.resuming_queue.set(false);
                queue.redisplay();
            }
            return;
        }
        self.resuming_queue.set(false);
        let known = next.target.is_some();
        self.cursor.replace(next);
        // Drop stale rows once their proof is lost. Showing the page again reads the
        // cursor anew, even if the same song plays.
        if remount {
            self.render(None, false);
            if known {
                return;
            }
        }
        queue.on_queue_change(None);
    }

    /// Change the queue from a page. Playing something returns to the player.
    pub async fn play(
        &self,
        entry: &Rc<Entry>,
        intent: Intent,
        active: Rc<dyn Fn() -> bool>,
    ) -> Result<(), IntentError> {
        if self.disposed.get() || self.changed() {
            return Ok(());
        }
        if !self.library.can_play() {
            self.open_settings();
            let adding = matches!(intent, Intent::Append { .. } | Intent::InsertNext { .. });
            return if adding { Err(IntentError::Unconfirmed) } else { Ok(()) };
        }
        let plays = matches!(intent, Intent::Single { .. } | Intent::Collection { .. });
        let queue = self.queue.borrow().clone();
        queue.act(intent, active).await?;
        if plays && Rc::ptr_eq(&self.entry(), entry) {
            self.navigate(Entry::new(Route::Now));
        }
        Ok(())
    }

    /// Change the queue from the queue page itself.
    pub async fn edit_queue(&self, intent: Intent) -> Result<Value, IntentError> {
        let known = queue_target(&self.playback.get()).is_some() && self.library.can_play();
        if self.disposed.get() || self.changed() || !known {
            return Err(IntentError::Unconfirmed);
        }
        let queue = self.queue.borrow().clone();
        queue.act(intent, Rc::new(|| true)).await
    }
}
