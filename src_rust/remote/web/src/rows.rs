//! Songs and links in a list, and the menus that open under them.

use crate::app::Entry;
use crate::artwork::art;
use crate::browse::{detail, label, words, Browse, Removal};
use crate::dom::{focus, scroll_nearest, try_find, Slot};
use crate::hearts::HeartButton;
use leptos::html::Div;
use leptos::prelude::*;
use remote_core::catalog::{id_text, numeric_id, Page, Route, Shelves};
use remote_core::contract::{IntentError, Repeat};
use remote_core::favorites::Heart;
use remote_core::json::truthy;
use remote_core::language::tr;
use remote_core::library::explain;
use remote_core::queue::{Context, ContextKind, Edit, Intent};
use remote_core::tr_format;
use serde_json::{json, Value};
use std::cell::Cell;
use std::collections::HashSet;
use std::rc::Rc;
use wasm_bindgen::JsCast;
use web_sys::{HtmlElement, MouseEvent};

/// The open menu of the page. Only one is open at a time.
pub struct Menu {
    slot: Slot,
    expanded: RwSignal<bool>,
    opener: HtmlElement,
}

impl Menu {
    pub fn close(self) {
        self.slot.clear();
        self.expanded.set(false);
        focus(&self.opener);
    }

    pub fn show<N: IntoView + 'static>(&self, content: impl FnOnce() -> N + 'static)
    where
        N::State: 'static,
    {
        self.slot.show(content);
    }

    pub fn focus_first(&self) {
        if let Some(first) = try_find::<HtmlElement>(&self.slot.parent, "button") {
            focus(&first);
        }
        scroll_nearest(&self.slot.parent);
    }
}

fn pressed(event: &MouseEvent) -> HtmlElement {
    event.current_target().expect("a pressed button").unchecked_into()
}

fn unavailable(item: &Value) -> bool {
    item["playable"] == false || item["available"] == false || truthy(&item["unavailable"])
}

impl Browse {
    /// Open a menu in `place`, or only close the one already open there.
    fn open_menu(&self, opener: HtmlElement, expanded: RwSignal<bool>, place: NodeRef<Div>) -> bool {
        let open = expanded.get_untracked();
        self.close_menu();
        let Some(place) = place.get_untracked().filter(|_| !open) else { return false };
        expanded.set(true);
        self.menu.replace(Some(Menu { slot: Slot::new(place.unchecked_into()), expanded, opener }));
        true
    }

    /// Play from a row. `list` is what the row belongs to, else the song plays alone.
    fn play(self: &Rc<Self>, track: Value, list: Option<Rc<Vec<Value>>>, busy: RwSignal<Option<bool>>) {
        if !self.current() || track["playable"] != true {
            return;
        }
        let signal = self.signal();
        let title = || self.collection_title.borrow().clone().unwrap_or_else(|| self.title.get());
        let intent = match list {
            Some(list) => {
                let index = track["originalIndex"].as_u64().unwrap_or(0) as usize;
                let context = match self.context() {
                    Some((kind, id)) => Context { kind, id, title: title() },
                    None => Context {
                        kind: ContextKind::MySongs,
                        id: "mysongs".into(),
                        title: tr("收藏歌曲", "Favorite tracks").into(),
                    },
                };
                Intent::Collection { tracks: (*list).clone(), index, context }
            }
            None => {
                let title = words(&track, &["title"]).unwrap_or_default().to_owned();
                let context = Context { kind: ContextKind::Track, id: id_text(&track["id"]), title };
                Intent::Single { track, context }
            }
        };
        self.say("");
        // The same row may be tapped again before the first reply.
        let request = self.select(Some(busy));
        let page = self.clone();
        leptos::task::spawn_local(async move {
            let result = page.app.play(&page.entry, intent, Rc::new(|| true)).await;
            if !page.selected(request) {
                return;
            }
            if let Err(error) = result {
                if page.current() && !signal.aborted() {
                    page.say(match error {
                        IntentError::Conflict => {
                            tr("佇列已變更，請重新選擇。", "The queue changed. Select again.")
                        }
                        IntentError::InvalidQueue => tr(
                            "曲目資料有誤，未變更播放佇列。",
                            "Invalid track data. Playback queue unchanged.",
                        ),
                        _ => tr("播放結果尚未確認，請查看現播。", "Check Now playing to confirm playback."),
                    });
                }
            }
            page.select(None);
        });
    }

    pub fn play_all(self: &Rc<Self>, start: Value, list: Rc<Vec<Value>>) -> AnyView {
        let busy = RwSignal::new(None);
        let page = self.clone();
        let play = move |_| page.play(start.clone(), Some(list.clone()), busy);
        view! {
            <button type="button" class="b-play" aria-label={tr("播放全部", "Play all")}
                aria-busy=move || busy.get().map(|b| b.to_string()) on:click=play>{tr("播放全部", "Play all")}</button>
        }
        .into_any()
    }

    /// Add songs to the queue that was playing when the menu opened.
    fn queue_options(self: &Rc<Self>, tracks: Rc<Vec<Value>>, opener: HtmlElement) -> AnyView {
        let shown = self.app.playback.get();
        // Without a selection the queue itself says why nothing can be added.
        let nothing = Edit { target: String::new(), cursor: 0, version: String::new() };
        let at = Edit::of(&shown).unwrap_or(nothing);
        let place = NodeRef::<Div>::new();
        let (signal, chosen, disabled) = (self.signal(), Rc::new(Cell::new(false)), RwSignal::new(false));
        let scope = self.entry.search.borrow().as_ref().map(|search| search.scope.clone());
        let option = |next: bool| {
            let first = if next {
                tr("下一首播放", "Play next")
            } else {
                tr("加到佇列末尾", "Add to end of queue")
            };
            let (text, busy) = (RwSignal::new(first.to_owned()), RwSignal::new(None::<bool>));
            let (page, tracks, at, opener) = (self.clone(), tracks.clone(), at.clone(), opener.clone());
            let (signal, chosen, scope) = (signal.clone(), chosen.clone(), scope.clone());
            let choose = move |event: MouseEvent| {
                let menu = pressed(&event);
                let active: Rc<dyn Fn() -> bool> = {
                    let (page, signal, scope) = (page.clone(), signal.clone(), scope.clone());
                    Rc::new(move || {
                        let searching = scope.as_ref().is_none_or(|scope| !scope.aborted());
                        page.current() && !signal.aborted() && searching && menu.is_connected()
                    })
                };
                if !active() || chosen.replace(true) {
                    return;
                }
                // Both buttons stay in place, disabled, until the menu is opened again.
                disabled.set(true);
                focus(&opener);
                busy.set(Some(true));
                let (tracks, at) = ((*tracks).clone(), at.clone());
                let intent =
                    if next { Intent::InsertNext { tracks, at } } else { Intent::Append { tracks, at } };
                let page = page.clone();
                leptos::task::spawn_local(async move {
                    let result = page.app.play(&page.entry, intent, active.clone()).await;
                    let said = match result {
                        Ok(()) if !next => tr("已加到佇列末尾", "Added to end of queue"),
                        Ok(()) if page.app.playback.get().repeat == Some(Repeat::One) => {
                            tr("已排到下一首\n單曲循環中", "Queued next\nRepeat one is on")
                        }
                        Ok(()) => tr("已排到下一首", "Playing next"),
                        Err(IntentError::EmptyQueue) => tr("請先選一首歌播放。", "Play a track first."),
                        Err(IntentError::PendingQueue) => {
                            tr("換曲中，請稍後重新選擇。", "Switching tracks. Select again in a moment.")
                        }
                        Err(IntentError::Conflict) => {
                            tr("佇列已變更，請重新選擇。", "The queue changed. Select again.")
                        }
                        Err(IntentError::InvalidQueue) => {
                            tr("曲目資料有誤，未變更佇列。", "Invalid track data. Queue unchanged.")
                        }
                        Err(IntentError::Unconfirmed) => {
                            tr("結果尚未確認，請查看「接下來」。", "Check Up next to confirm.")
                        }
                    };
                    if active() {
                        busy.set(Some(false));
                        text.set(said.to_owned());
                    }
                });
            };
            view! {
                <button type="button" aria-label=move || text.get() aria-live="polite"
                    disabled=move || disabled.get() aria-busy=move || busy.get().map(|b| b.to_string())
                    on:click=choose>{move || text.get()}</button>
            }
        };
        view! { <div class="b-queue" node_ref=place>{option(true)}{option(false)}</div> }.into_any()
    }

    /// Links to the stations of a song and its artist. `opener` is the menu they are in.
    pub fn radio_links(self: &Rc<Self>, track: &Value, opener: Option<&str>, seed: bool) -> AnyView {
        if !self.app.catalog.borrow().radio_enabled() {
            return ().into_any();
        }
        let artist = if track["artist_id"].is_null() { &track["artistId"] } else { &track["artist_id"] };
        let stations = [
            ("trackRadio", &track["id"], words(track, &["title"])),
            ("artistRadio", artist, words(track, &["artist"])),
        ];
        let link = |(kind, id, name): (&'static str, &Value, Option<&str>)| {
            let id = id_text(id);
            let route =
                if kind == "trackRadio" { Route::TrackRadio { id } } else { Route::ArtistRadio { id } };
            let label = label(&route);
            let title = name.map_or(label.to_owned(), |name| format!("{name} · {label}"));
            let key = opener.unwrap_or(kind).to_owned();
            let own_key = opener.is_none().then_some(kind);
            let page = self.clone();
            let open = move |_| page.go(Entry::titled(route.clone(), Some(title.clone())), &key);
            let credit = name.filter(|_| seed).map(|name| view! { <small>{name.to_owned()}</small> });
            view! {
                <button type="button" class=seed.then_some("b-link") aria-label=label data-focus-key=own_key
                    on:click=open><span>{label}</span>{credit}</button>
            }
        };
        stations.into_iter().filter(|(_, id, _)| numeric_id(id)).map(link).collect_view().into_any()
    }

    /// The heart of the album or artist this page is about.
    pub fn page_heart(self: &Rc<Self>, route: &Route) -> Option<AnyView> {
        if !self.app.favorites.enabled() {
            return None;
        }
        let (kind, id) = match route {
            Route::Album { id } => (Heart::Album, id),
            Route::Artist { id } if self.app.library.enabled() => (Heart::Artist, id),
            _ => return None,
        };
        Some(self.heart(kind, id))
    }

    fn heart(&self, kind: Heart, id: &str) -> AnyView {
        let heart = HeartButton::new(&self.app.favorites, kind, id);
        let view = heart.view(true);
        // Keep it up to date for as long as it is on the page.
        StoredValue::new_local(heart);
        view.into_any()
    }

    pub fn track_row(
        self: &Rc<Self>,
        track: &Value,
        list: Option<Rc<Vec<Value>>>,
        place: Option<u64>,
    ) -> AnyView {
        let track = track.clone();
        let playable = track["playable"] == true;
        let name = words(&track, &["title"]).unwrap_or(tr("無標題", "Untitled")).to_owned();
        let key = format!("track-{}-{}", track["originalIndex"], id_text(&track["id"]));
        let more_key = format!("more-{key}");
        let artists = track["artists"][0]["name"].as_str().filter(|name| !name.is_empty());
        let credit = words(&track, &["artist"]).or(artists).or_else(|| words(&track, &["sub_title"]));
        let credit =
            if playable { credit.map(str::to_owned) } else { Some(tr("無法播放", "Unavailable").into()) };
        let place = place.map(|place| tr_format!("第 {place} 首", "Track {place}"));
        let line = [place.clone(), credit].into_iter().flatten().collect::<Vec<_>>().join(" · ");
        let time = track["duration"].as_f64().map(f64::floor).filter(|d| *d > 0.0);
        let time =
            time.map(|d| view! { <small class="b-time">{remote_core::format::clock(Some(d))}</small> });
        let busy = RwSignal::new(None);
        let play = {
            let (page, track) = (self.clone(), track.clone());
            move |_| page.play(track.clone(), list.clone(), busy)
        };
        let cover = words(&track, &["cover"]).unwrap_or_default().to_owned();
        let menu = self.track_menu(track, playable, &name, more_key);
        view! {
            <div class="b-row">
                <button type="button" class="b-link" aria-label=tr_format!("播放 {name}", "Play {name}") aria-description=place
                    data-focus-key=key disabled=!playable aria-busy=move || busy.get().map(|b| b.to_string())
                    on:click=play>
                    {art(&cover, None)}
                    <span class="b-copy"><strong>{name.clone()}</strong><small>{line}</small></span>
                    {time}
                </button>
                {menu}
            </div>
        }
        .into_any()
    }

    /// The links of one song that lead to another page.
    fn track_links(self: &Rc<Self>, track: &Value, key: &str) -> Vec<AnyView> {
        let id = |snake: &str, camel: &str| {
            let id = if track[snake].is_null() { &track[camel] } else { &track[snake] };
            numeric_id(id).then(|| id_text(id))
        };
        let artist = id("artist_id", "artistId")
            .map(|id| (tr("前往歌手", "Go to artist"), Route::Artist { id }, "artist"));
        let album =
            id("album_id", "albumId").map(|id| (tr("前往專輯", "Go to album"), Route::Album { id }, "album"));
        let link = |(label, route, name): (&'static str, Route, &str)| {
            let title = words(track, &[name]).map(str::to_owned);
            let (page, key) = (self.clone(), key.to_owned());
            let open = move |_| page.go(Entry::titled(route.clone(), title.clone()), &key);
            view! { <button type="button" aria-label=label on:click=open>{label}</button> }.into_any()
        };
        [artist, album].into_iter().flatten().map(link).collect()
    }

    fn track_menu(self: &Rc<Self>, track: Value, playable: bool, name: &str, key: String) -> Option<AnyView> {
        let hearts = self.app.favorites.enabled() && numeric_id(&track["id"]);
        let radio = self.app.catalog.borrow().radio_enabled();
        let known = ["artist_id", "artistId", "album_id", "albumId"].iter().any(|id| numeric_id(&track[*id]));
        if !(playable || hearts || known || (radio && numeric_id(&track["id"]))) {
            return None;
        }
        let (expanded, place) = (RwSignal::new(false), NodeRef::<Div>::new());
        let (page, focus_key) = (self.clone(), key.clone());
        let toggle = move |event: MouseEvent| {
            let opener = pressed(&event);
            if !page.open_menu(opener.clone(), expanded, place) {
                return;
            }
            focus(&opener);
            let (owner, track, key) = (page.clone(), track.clone(), focus_key.clone());
            let content = move || {
                let heart = hearts.then(|| owner.heart(Heart::Track, &id_text(&track["id"])));
                let links = owner.track_links(&track, &key);
                let radio = owner.radio_links(&track, Some(&key), false);
                let queue = playable.then(|| owner.queue_options(Rc::new(vec![track]), opener));
                view! { <div class="b-actions">{heart}{links}{radio}{queue}</div> }
            };
            if let Some(menu) = &*page.menu.borrow() {
                menu.show(content);
                scroll_nearest(&menu.slot.parent);
            }
        };
        let view = view! {
            <button type="button" class="b-more" aria-label=tr_format!("更多 {name}", "More by {name}") data-focus-key=key
                aria-expanded=move || expanded.get().to_string() on:click=toggle>"⋯"</button>
            <div class="b-menu" node_ref=place></div>
        };
        Some(view.into_any())
    }

    /// A link to an album, artist, playlist, Mix or genre.
    pub fn link(
        self: &Rc<Self>,
        item: &Value,
        kind: &'static str,
        covers: Option<&HashSet<String>>,
    ) -> AnyView {
        let id = id_text(&item["id"]);
        let collection = matches!(self.route(), Route::Collection { .. });
        let own = collection && kind == "playlist" && self.app.library.enabled();
        let route = match kind {
            "album" => Route::Album { id: id.clone() },
            "artist" => Route::Artist { id: id.clone() },
            "mix" => Route::Mix { id: id.clone() },
            "genre" => Route::Genre { id: id.clone(), section: None },
            _ => Route::Playlist { id: id.clone(), library: own },
        };
        let title = words(item, &["name", "label", "title"]).map(str::to_owned);
        let fallback = if collection { tr("無標題", "Untitled") } else { label(&route) };
        let name = title.clone().unwrap_or_else(|| fallback.to_owned());
        let (key, disabled) = (format!("{kind}-{id}"), unavailable(item));
        let hits = item["hits"].as_u64().filter(|_| collection && kind == "playlist");
        let open = {
            let (page, key) = (self.clone(), key.clone());
            let title = if collection { title } else { Some(name.clone()) };
            move |_| {
                let next = Entry::titled(route.clone(), title.clone());
                if hits.is_some() {
                    // The playlist opens on the songs that matched, with a search of its own.
                    next.search.replace(page.entry.search.borrow().clone());
                }
                page.go(next, &key);
            }
        };
        let image = words(item, &["image_url", "cover"]);
        if kind == "genre" {
            let cover = image.filter(|url| covers.is_some_and(|covers| covers.contains(*url)));
            let cover = cover.map(|url| art(url, None));
            return view! {
                <button type="button" class="b-tile b-genre" aria-label=name.clone() data-focus-key=key
                    disabled=disabled on:click=open><strong>{name.clone()}</strong>{cover}</button>
            }
            .into_any();
        }
        let search = self.route() == Route::Search;
        let subtitle = if disabled {
            Some(tr("無法播放", "Unavailable").to_owned())
        } else if let Some(hits) = hits {
            Some(tr_format!("{hits} 首符合", "{hits} matches"))
        } else {
            let creator = words(item, &["creator"]).filter(|_| search);
            words(item, &["sub_title", "artist"]).or(creator).map(str::to_owned)
        };
        let described = subtitle.clone().filter(|_| hits.is_some());
        let subtitle = subtitle.filter(|_| !(collection && kind == "artist"));
        let other =
            words(item, &["image_fallback_url"]).filter(|_| (collection && kind == "playlist") || search);
        let cover = image.or(other).unwrap_or_default();
        let kind_label = (kind != "mix" && !collection).then(|| {
            let text = match kind {
                "album" => tr("專輯", "Albums"),
                "artist" => tr("歌手", "Artists"),
                _ => tr("歌單", "Playlists"),
            };
            view! { <small>{text}</small> }
        });
        view! {
            <button type="button" class=if kind == "mix" { "b-tile b-mix" } else { "b-link b-row" }
                aria-label=name.clone() aria-description=described data-focus-key=key disabled=disabled on:click=open>
                {art(cover, other)}
                {kind_label}
                <span class="b-copy"><strong>{name.clone()}</strong>
                    {subtitle.map(|text| view! { <small>{text}</small> })}</span>
            </button>
        }
        .into_any()
    }

    /// The menu of a whole album, playlist or Mix.
    pub fn detail_menu(self: &Rc<Self>, data: &Page, tracks: Option<Rc<Vec<Value>>>) -> Option<AnyView> {
        let playlist = data.playlist.clone().unwrap_or(Value::Null);
        let owned = playlist["owned"].as_bool();
        let own = matches!(self.route(), Route::Playlist { library: true, .. });
        let state = data.library.as_ref().map(|image| image.body.clone()).unwrap_or_default();
        let op = if owned == Some(true) { "delete" } else { "unfollow" };
        let scoped = state["shelf"] == "playlist";
        let ticket = playlist["ticket"].as_str().filter(|s| !s.is_empty());
        let removable = own
            && (!scoped || (state["shelf_complete"] == true && ticket.is_some()))
            && owned.is_some()
            && truthy(&state["can_start"])
            && matches!(state["status"].as_str(), Some("ready" | "off_confirmed"))
            && truthy(&state["capabilities"][op]);
        if !removable && tracks.is_none() {
            return None;
        }
        let removal = removable.then(|| {
            let mut change =
                json!({"type": "playlist", "key": playlist["key"], "op": op, "revision": state["revision"]});
            if scoped {
                change["ticket"] = json!(ticket);
            }
            let name = words(&playlist, &["name"]).unwrap_or(tr("無標題", "Untitled")).to_owned();
            Rc::new(Removing { change, name, owned: owned == Some(true), scope: self.app.library.scope() })
        });
        let (expanded, place) = (RwSignal::new(false), NodeRef::<Div>::new());
        let locked = RwSignal::new(self.removal.borrow().is_some());
        let page = self.clone();
        let toggle = move |event: MouseEvent| {
            let opener = pressed(&event);
            if locked.get_untracked() || !page.open_menu(opener.clone(), expanded, place) {
                return;
            }
            let (owner, tracks, removal) = (page.clone(), tracks.clone(), removal.clone());
            let content = move || {
                let searched = owner.entry.search.borrow().is_some();
                let queue = tracks.map(|tracks| {
                    let count = tracks.len();
                    let note =
                        searched.then(|| view! { <small>{tr_format!("整份歌單，共 {count} 首", "Entire playlist · {count} tracks")}</small> });
                    view! { {owner.queue_options(tracks, opener)}{note} }
                });
                let remove = removal.map(|removal| owner.removal_option(removal, locked));
                view! { {queue}{remove} }
            };
            if let Some(menu) = &*page.menu.borrow() {
                menu.show(content);
                menu.focus_first();
            }
        };
        let name = tr_format!("{}選項", "{} options", label(&self.route()));
        debug_assert!(detail(&self.route()));
        let view = view! {
            <button type="button" class="b-more" aria-label=name disabled=move || locked.get()
                aria-expanded=move || expanded.get().to_string() on:click=toggle>"⋯"</button>
            <div class="b-menu" node_ref=place></div>
        };
        Some(view.into_any())
    }

    fn removal_option(self: &Rc<Self>, removal: Rc<Removing>, locked: RwSignal<bool>) -> AnyView {
        let page = self.clone();
        if !removal.owned {
            let unfollow = move |event: MouseEvent| page.remove(&event, &removal, locked);
            return view! { <button type="button" aria-label={tr("取消收藏", "Remove from favorites")} on:click=unfollow>{tr("取消收藏", "Remove from favorites")}</button> }.into_any();
        }
        // The installed player can run in a frame that may not open system dialogs.
        let ask = move |_| {
            let (owner, removal) = (page.clone(), removal.clone());
            let content = move || {
                let (cancel, confirm) = (owner.clone(), owner);
                let name = removal.name.clone();
                let confirmed = move |event: MouseEvent| confirm.remove(&event, &removal, locked);
                view! {
                    <p id="playlist-delete-warning">{tr_format!("確定要從 TIDAL 刪除整份歌單「{name}」嗎？", "Delete the entire playlist “{name}” from TIDAL?")}</p>
                    <div class="b-actions">
                        <button type="button" aria-label={tr("取消", "Cancel")} aria-describedby="playlist-delete-warning"
                            on:click=move |_| cancel.close_menu()>{tr("取消", "Cancel")}</button>
                        <button type="button" aria-label={tr("確認刪除", "Delete")} aria-describedby="playlist-delete-warning"
                            on:click=confirmed>{tr("確認刪除", "Delete")}</button>
                    </div>
                }
            };
            if let Some(menu) = &*page.menu.borrow() {
                menu.show(content);
                if let Some(cancel) = try_find::<HtmlElement>(&menu.slot.parent, "button") {
                    let _ = cancel.focus();
                }
            }
        };
        view! { <button type="button" aria-label={tr("刪除歌單", "Delete playlist")} on:click=ask>{tr("刪除歌單", "Delete playlist")}</button> }.into_any()
    }

    fn remove(self: &Rc<Self>, event: &MouseEvent, removal: &Rc<Removing>, locked: RwSignal<bool>) {
        if !self.current()
            || removal.scope.aborted()
            || !pressed(event).is_connected()
            || locked.get_untracked()
        {
            return;
        }
        self.close_menu();
        locked.set(true);
        let text = if removal.owned {
            tr("正在刪除歌單…", "Deleting playlist…")
        } else {
            tr("正在取消收藏…", "Removing from favorites…")
        };
        self.removal.replace(Some(Removal { text: text.into(), busy: true }));
        self.tell(text, true);
        let mut change = removal.change.clone();
        if removal.owned {
            change["confirm"] = json!(true);
        }
        let (page, scope) = (self.clone(), removal.scope.clone());
        leptos::task::spawn_local(async move {
            let Err(error) = page.app.library.edit(change).await else { return };
            if page.current() && !scope.aborted() {
                let text = tr_format!(
                    "{} 請重新進入收藏核對。",
                    "{} Reopen your collection to verify.",
                    explain(&error)
                );
                page.removal.replace(Some(Removal { text: text.clone(), busy: false }));
                page.say(text);
            }
        });
    }
}

/// A playlist that can be removed, as it was when its page was drawn.
struct Removing {
    change: Value,
    name: String,
    owned: bool,
    scope: remote_core::io::AbortSignal,
}
