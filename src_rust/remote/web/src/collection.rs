//! The listener's own collection: four shelves, and a search over all of them.

use crate::app::Entry;
use crate::browse::{Browse, Search};
use crate::dom::{find, focus, local_storage, save_local, try_find};
use crate::fold::fold;
use leptos::prelude::*;
use remote_core::catalog::{collection_matches, Page, Route, Shelves};
use remote_core::language::tr;
use remote_core::nuc_cache::Shelf;
use serde_json::Value;
use std::cell::RefCell;
use std::rc::Rc;
use wasm_bindgen::JsCast;
use web_sys::{HtmlElement, HtmlInputElement};

fn name(shelf: Shelf) -> &'static str {
    match shelf {
        Shelf::Songs => tr("歌曲", "Tracks"),
        Shelf::Albums => tr("專輯", "Albums"),
        Shelf::Artists => tr("歌手", "Artists"),
        Shelf::Playlists => tr("歌單", "Playlists"),
    }
}

fn place(shelf: Shelf) -> usize {
    Shelf::ALL.iter().position(|s| *s == shelf).unwrap_or(0)
}

fn search_label() -> &'static str {
    tr("搜尋我的收藏", "Search my collection")
}

fn sort_options(shelf: Shelf) -> Vec<(&'static str, &'static str)> {
    match shelf {
        Shelf::Songs => vec![
            ("added", tr("加入日期", "Date added")),
            ("title", tr("歌名", "Track title")),
            ("album", tr("專輯", "Albums")),
            ("artist", tr("歌手", "Artists")),
        ],
        Shelf::Albums => {
            vec![
                ("added", tr("加入日期", "Date added")),
                ("title", tr("專輯名稱", "Album title")),
                ("artist", tr("歌手", "Artists")),
                ("release", tr("發行日期", "Release date")),
            ]
        }
        Shelf::Artists => {
            vec![("added", tr("加入日期", "Date added")), ("title", tr("歌手名稱", "Artist name"))]
        }
        Shelf::Playlists => vec![
            ("added", tr("加入日期", "Date added")),
            ("modified", tr("修改日期", "Date modified")),
            ("title", tr("歌單名稱", "Playlist name")),
        ],
    }
}

fn sort_key(shelf: Shelf) -> String {
    format!("extreme.collection.sort.{}", shelf.wire())
}

fn choice(shelf: Shelf) -> &'static str {
    let saved = local_storage(&sort_key(shelf));
    sort_options(shelf).iter().find(|(key, _)| Some(*key) == saved.as_deref()).map_or("added", |item| item.0)
}

fn sort_rows(rows: &mut [Value], shelf: Shelf, key: &str) {
    let date = match key {
        "added" => Some("added_at"),
        "modified" => Some("last_updated"),
        "release" => Some("release_date"),
        _ => None,
    };
    if let Some(date) = date {
        rows.sort_by_cached_key(|row| {
            let time = row[date].as_str().map(js_sys::Date::parse).filter(|n| n.is_finite());
            std::cmp::Reverse(time.map(|n| n as i64))
        });
    } else {
        let options = js_sys::Object::new();
        let _ = js_sys::Reflect::set(&options, &"numeric".into(), &true.into());
        let _ = js_sys::Reflect::set(&options, &"sensitivity".into(), &"base".into());
        let locales = js_sys::Array::of1(&tr("zh-Hant", "en").into());
        let compare = js_sys::Intl::Collator::new(&locales, &options).compare();
        let name = |row: &Value| {
            row[key]
                .as_str()
                .filter(|s| !s.is_empty())
                .or_else(|| if key == "title" { row["name"].as_str() } else { None })
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(wasm_bindgen::JsValue::from_str)
        };
        rows.sort_by(|a, b| match (name(a), name(b)) {
            (Some(a), Some(b)) => compare
                .call2(&wasm_bindgen::JsValue::NULL, &a, &b)
                .ok()
                .and_then(|v| v.as_f64())
                .unwrap_or_default()
                .total_cmp(&0.0),
            (a, b) => a.is_none().cmp(&b.is_none()),
        });
    }
    if shelf == Shelf::Songs {
        for (index, row) in rows.iter_mut().enumerate() {
            row["originalIndex"] = index.into();
        }
    }
}

impl Browse {
    fn current_shelf(&self) -> Shelf {
        match self.route() {
            Route::Collection { shelf } => shelf,
            _ => Shelf::Songs,
        }
    }

    fn sort_control(self: &Rc<Self>) -> impl IntoView {
        let dialog = NodeRef::<leptos::html::Dialog>::new();
        let page = self.clone();
        let selection = RwSignal::new(None::<Shelf>);
        let open = move |_| {
            selection.set(Some(page.current_shelf()));
            if let Some(modal) = dialog.get_untracked() {
                let _ = modal.show_modal();
            }
        };
        let owner = StoredValue::new_local(self.clone());
        let options = move || {
            selection.get().map(|shelf| {
                let selected = choice(shelf);
                sort_options(shelf).iter().map(|&(key, label)| {
                let page = owner.get_value();
                let checked = selected == key;
                let pick = move |_| {
                    if let Some(modal) = dialog.get_untracked() { modal.close(); }
                    if key == selected || !page.current() || page.current_shelf() != shelf { return; }
                    save_local(&sort_key(shelf),key);
                    page.entry.scroll_top.set(0);
                    page.app.main.set_scroll_top(0);
                    page.entry.focus_key.take();
                    let data = page.shelf.borrow().clone();
                    if let Some(data) = data { page.draw(data); }
                };
                view! { <label>{label}<input type="radio" name="collection-sort" value=key checked=checked
                    autofocus=checked on:click=pick /></label> }
            }).collect_view()
            })
        };
        view! {
            <button type="button" class="b-sort" aria-haspopup="dialog" aria-label={tr("排序", "Sort")} on:click=open></button>
            <dialog class="b-sort-dialog" aria-label={tr("排序", "Sort")} node_ref=dialog
                on:close=move |_| selection.set(None)
                on:keydown=move |event: web_sys::KeyboardEvent| { if event.key()=="Escape" { event.stop_propagation(); } }>
                <h2>{tr("排序方式", "Sort by")}</h2>{options}
                <button type="button" class="b-cancel" on:click=move |_| {
                    if let Some(modal) = dialog.get_untracked() { modal.close(); }
                }>{tr("取消", "Cancel")}</button>
            </dialog>
        }
    }

    pub fn collection_head(self: &Rc<Self>, heading: AnyView) -> AnyView {
        let page = self.clone();
        let search = self.entry.search.borrow().as_ref().map(|search| search.text.borrow().clone());
        let Some(text) = search else {
            let open = move |_| {
                if !page.current() {
                    return;
                }
                page.entry.focus_key.replace(Some("find".into()));
                let next = Entry::new(Route::Collection { shelf: page.current_shelf() });
                let scope = page.app.library.scope();
                next.search.replace(Some(Search { scope, text: RefCell::default() }));
                page.app.navigate(next);
            };
            return view! {
                {heading}
                {self.sort_control()}
                <button type="button" class="b-find" aria-label=search_label() on:click=open>
                    <span class="b-lens" aria-hidden="true"></span></button>
            }
            .into_any();
        };
        let on = |run: fn(&Rc<Self>)| {
            let page = self.clone();
            move || run(&page)
        };
        let (start, end) = (on(|page| page.composing.set(true)), on(Self::filter_composed));
        let (change, clear) = (on(Self::filter), on(Self::clear_filter));
        let entry = self.entry.clone();
        view! {
            <div class="b-search">
                <span class="b-lens" aria-hidden="true"></span>
                <input type="search" autocomplete="off" spellcheck="false" placeholder=search_label() aria-label=search_label()
                    value=text on:focus=move |_| drop(entry.focus_key.take())
                    on:compositionstart=move |_| start() on:compositionend=move |_| end()
                    on:input=move |event| {
                        let composing = event.dyn_ref::<web_sys::InputEvent>().is_some_and(|e| e.is_composing());
                        if !composing { change() }
                    }/>
                <button type="button" aria-label={tr("清空搜尋", "Clear search")} on:click=move |_| clear()></button>
            </div>
            <button type="button" class="b-cancel" aria-label={tr("關閉收藏搜尋", "Close collection search")} on:click=move |_| page.app.back()>{tr("取消", "Cancel")}</button>
        }
        .into_any()
    }

    pub fn focus_collection_header(&self) {
        let head: HtmlElement = find(&self.app.main, ".b-head");
        let key = self.entry.focus_key.borrow().clone();
        let empty = self.entry.search.borrow().as_ref().map(|search| search.text.borrow().is_empty());
        let target = match empty {
            None if key.as_deref() == Some("find") => try_find::<HtmlElement>(&head, ".b-find"),
            Some(true) if key.is_none() => try_find(&head, "input"),
            _ => None,
        };
        if let Some(target) = target {
            focus(&target);
        }
    }

    fn filter_input(&self) -> HtmlInputElement {
        find(&self.app.main, ".b-head input")
    }

    fn filter_composed(self: &Rc<Self>) {
        self.composing.set(false);
        self.filter();
    }

    fn clear_filter(self: &Rc<Self>) {
        self.composing.set(false);
        self.filter_input().set_value("");
        self.filter();
        let _ = self.filter_input().focus();
    }

    /// Search what is already here. Nothing is asked of the player.
    fn filter(self: &Rc<Self>) {
        let value = self.filter_input().value();
        let same = self.entry.search.borrow().as_ref().is_none_or(|search| *search.text.borrow() == value);
        if !self.current() || self.composing.get() || same {
            return;
        }
        if let Some(search) = &*self.entry.search.borrow() {
            search.text.replace(value);
        }
        self.entry.scroll_top.set(0);
        self.app.main.set_scroll_top(0);
        let data = self.shelf.borrow().clone();
        if let Some(data) = data {
            self.draw(data);
        }
    }

    pub fn shelves(self: &Rc<Self>) -> impl IntoView {
        let own = self.app.library.enabled();
        let shelves: Vec<Shelf> = Shelf::ALL.into_iter().filter(|s| own || *s != Shelf::Artists).collect();
        if !shelves.contains(&self.current_shelf()) {
            self.entry.route.replace(Route::Collection { shelf: Shelf::Songs });
        }
        let chosen = RwSignal::new(self.current_shelf());
        let searching = self.entry.search.borrow().is_some();
        let at = {
            let shelves = shelves.clone();
            move |shelf: Shelf| shelves.iter().position(|s| *s == shelf).unwrap_or(0) as i32
        };
        let tab = |shelf: Shelf| {
            let (page, at) = (self.clone(), at.clone());
            let open = move |_| {
                let last = page.current_shelf();
                if !page.current() || last == shelf {
                    return;
                }
                page.entry.route.replace(Route::Collection { shelf });
                chosen.set(shelf);
                page.entry.scroll_top.set(0);
                page.app.main.set_scroll_top(0);
                page.entry.focus_key.take();
                page.load((at(shelf) - at(last)).signum());
            };
            let (matches, label) = (self.matches, name(shelf));
            let id = format!("matches-{}", shelf.wire());
            let described = searching.then(|| id.clone());
            let content = if searching {
                let count = move || matches.with(|m| m[place(shelf)].clone());
                view! { <span>{label}</span><small id=id>{count}</small> }.into_any()
            } else {
                label.into_any()
            };
            view! {
                <button type="button" aria-label=label aria-pressed=move || (chosen.get() == shelf).to_string()
                    aria-describedby=described on:click=open>{content}</button>
            }
        };
        let tabs = shelves.iter().map(|shelf| tab(*shelf)).collect_view();
        let style = move || format!("--shelf:{}", at(chosen.get()));
        view! { <div class="b-filters b-shelves" role="group" aria-label={tr("收藏類別", "Collection categories")} style=style>{tabs}</div> }
    }

    pub fn shelf_rows(self: &Rc<Self>, data: Rc<Page>, shelf: Shelf) -> AnyView {
        self.shelf.replace(Some(data.clone()));
        let query = self.entry.search.borrow().as_ref().map(|search| fold(&search.text.borrow()));
        let found =
            query.filter(|q| !q.is_empty()).map(|query| collection_matches(&data, shelf, &query, &fold));
        let single = data.library.as_ref().is_some_and(|image| image.body["shelf"].is_string());
        let incomplete = data.library.as_ref().is_some_and(|image| {
            image.body["collection_complete"] == false && image.body["shelf_complete"] != true
        });
        let counts = found.as_ref().filter(|_| !incomplete).map(|found| {
            std::array::from_fn(|i| {
                if single && i != place(shelf) {
                    String::new()
                } else {
                    found.counts[i].to_string()
                }
            })
        });
        self.matches.set(counts.unwrap_or_default());
        let unit = match shelf {
            Shelf::Songs => tr("首", "tracks"),
            Shelf::Albums => tr("張", "albums"),
            Shelf::Artists => tr("位", "artists"),
            Shelf::Playlists => tr("份", "playlists"),
        };
        let total = data.items.len();
        self.count.set(if incomplete {
            tr("數量未確認", "Count unknown").to_owned()
        } else {
            format!("{total} {unit}")
        });
        let searched = found.is_some();
        let mut rows = found.map_or_else(|| data.items.clone(), |found| found.rows);
        if single || data.library.as_ref().is_some_and(|image| image.body["mode"] == "sync") {
            sort_rows(&mut rows, shelf, choice(shelf));
        }
        if rows.is_empty() && (incomplete || searched) {
            self.say(if incomplete {
                tr(
                    "尚未取得完整收藏，請下次進入時核對。",
                    "Collection incomplete. Check again next time you open it.",
                )
            } else {
                tr("這個分類沒有符合的收藏。", "No matches in this category.")
            });
            return ().into_any();
        }
        let kind = match shelf {
            Shelf::Songs => return self.details(data, Some(rows)),
            Shelf::Albums => "album",
            Shelf::Artists => "artist",
            Shelf::Playlists => "playlist",
        };
        if rows.is_empty() {
            self.say(match shelf {
                Shelf::Albums => tr("還沒有收藏專輯。", "No favorite albums yet."),
                Shelf::Artists => tr("還沒有收藏歌手。", "No favorite artists yet."),
                _ => tr("還沒有歌單。", "No playlists yet."),
            });
        }
        rows.iter().map(|item| self.link(item, kind, None)).collect_view().into_any()
    }
}
