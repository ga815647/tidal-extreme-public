//! What plays next. Every tap acts on the row that was under the finger.

use crate::app::{App, Page as Mount};
use crate::dom::{
    active_element, closest, find_all, focus, listen, scroll_nearest, try_find, Listener, Mounted, Slot,
};
use leptos::prelude::*;
use remote_core::contract::{IntentError, Repeat};
use remote_core::io::Host;
use remote_core::language::tr;
use remote_core::listen::Subscription;
use remote_core::queue::{artwork, playable, protected_through, Edit, Intent, QueueSnapshot};
use remote_core::tr_format;
use serde_json::Value;
use std::cell::{Cell, RefCell};
use std::rc::Rc;
use wasm_bindgen::JsCast;
use web_sys::{HtmlElement, KeyboardEvent, MouseEvent};

/// The result of a move, kept where it was pressed. A quick second tap there must not
/// land on the song that would otherwise slide underneath.
struct Receipt {
    index: usize,
    controls: HtmlElement,
    x: f64,
    y: f64,
    at: Cell<f64>,
}

struct OpenMenu {
    slot: Slot,
    more: HtmlElement,
    expanded: RwSignal<bool>,
}

struct QueuePage {
    app: Rc<App>,
    root: HtmlElement,
    status: RwSignal<String>,
    count: RwSignal<String>,
    list: RefCell<Option<Slot>>,
    menu: RefCell<Option<OpenMenu>>,
    receipt: RefCell<Option<Rc<Receipt>>>,
    /// Keeps the result alive after its row is drawn again.
    kept: RefCell<Option<Slot>>,
    first: Cell<bool>,
    closed: Cell<bool>,
    action: Cell<u64>,
    held: RefCell<Option<(Mounted, Vec<Listener>, Subscription)>>,
}

pub fn mount(app: &Rc<App>) -> Mount {
    let page = Rc::new(QueuePage {
        app: app.clone(),
        root: app.main.clone(),
        status: RwSignal::new(tr("正在讀取佇列…", "Loading queue…").into()),
        count: RwSignal::new(String::new()),
        list: RefCell::default(),
        menu: RefCell::default(),
        receipt: RefCell::default(),
        kept: RefCell::default(),
        first: Cell::new(true),
        closed: Cell::new(false),
        action: Cell::new(0),
        held: RefCell::default(),
    });
    let shown = {
        let (status, count, app) = (page.status, page.count, app.clone());
        crate::dom::mount(&page.root, move || {
            view! {
                <section class="next-queue">
                    <header>
                        <button type="button" aria-label={tr("返回", "Back")} on:click=move |_| app.back()>"‹"</button>
                        <h2>{tr("接下來", "Up next")}</h2><small>{move || count.get()}</small>
                    </header>
                    <p role="status">{move || status.get()}</p>
                    <div></div>
                </section>
            }
        })
    };
    page.list.replace(Some(Slot::new(crate::dom::find(&page.root, ".next-queue > div"))));
    let on = |target: &web_sys::EventTarget, kind, run: fn(&Rc<QueuePage>, &web_sys::Event)| {
        let page = Rc::downgrade(&page);
        listen(target, kind, move |event| {
            if let Some(page) = page.upgrade().filter(|page| !page.closed.get()) {
                run(&page, &event);
            }
        })
    };
    let listeners = vec![
        on(&page.root, "keydown", QueuePage::escape),
        on(&document(), "visibilitychange", |page, _| page.refresh()),
    ];
    let subscription = {
        let page = Rc::downgrade(&page);
        let queue = app.queue.borrow().clone();
        queue.subscribe(Rc::new(move |data: &Option<Rc<QueueSnapshot>>| {
            if let Some(page) = page.upgrade().filter(|page| !page.closed.get()) {
                page.draw(data.as_ref());
            }
        }))
    };
    page.held.replace(Some((shown, listeners, subscription)));
    page.refresh();
    Mount { leave: Box::new(move || page.leave()) }
}

impl QueuePage {
    fn leave(&self) {
        self.closed.set(true);
        self.menu.take();
        self.receipt.take();
        self.kept.take();
        let list = self.list.take();
        if let Some(list) = list {
            list.clear();
        }
        let held = self.held.take();
        drop(held);
    }

    fn refresh(&self) {
        let queue = self.app.queue.borrow().clone();
        queue.on_queue_change(None);
    }

    fn close_menu(&self) -> bool {
        let menu = self.menu.take();
        let open = menu.is_some();
        if let Some(menu) = menu {
            menu.slot.clear();
            menu.expanded.try_set(false);
            focus(&menu.more);
        }
        open
    }

    fn clear_receipt(&self) {
        let receipt = self.receipt.take();
        if let Some(receipt) = receipt {
            receipt.controls.remove();
        }
        let kept = self.kept.take();
        drop(kept);
    }

    fn focus_more(&self, index: usize) {
        if let Some(more) = try_find::<HtmlElement>(&self.root, &format!("[data-queue-more=\"{index}\"]")) {
            focus(&more);
        }
    }

    fn escape(self: &Rc<Self>, event: &web_sys::Event) {
        if event.unchecked_ref::<KeyboardEvent>().key() != "Escape" {
            return;
        }
        let receipt = self.receipt.borrow().clone();
        if self.menu.borrow().is_none() && receipt.is_none() {
            return;
        }
        event.stop_propagation();
        self.close_menu();
        if let Some(receipt) = receipt {
            self.focus_more(receipt.index);
        }
        self.clear_receipt();
    }

    fn draw(self: &Rc<Self>, data: Option<&Rc<QueueSnapshot>>) {
        let menu = self.menu.take();
        let focused = active_element();
        let marked = |name: &str| focused.as_ref().and_then(|el| el.get_attribute(name));
        let (row, more) = (marked("data-queue-index"), marked("data-queue-more"));
        let receipt = self.receipt.borrow().clone();
        if let Some(receipt) = &receipt {
            // Take the result out before its row goes, and keep what makes it work.
            receipt.controls.remove();
            if let Some(menu) = menu {
                self.kept.replace(Some(menu.slot));
            }
        }
        let list = self.list.borrow();
        let Some(list) = list.as_ref() else { return };
        let Some(data) = data.cloned() else {
            self.count.set(String::new());
            self.status
                .set(tr("無法讀取佇列，請重新載入。", "Could not read queue. Reload to try again.").into());
            let page = self.clone();
            list.show(
                move || view! { <button type="button" on:click=move |_| page.refresh()>{tr("重新載入", "Reload")}</button> },
            );
            if let Some(receipt) = &receipt {
                let _ = list.parent.prepend_with_node_1(&receipt.controls);
            }
            return;
        };
        let live = self.app.playback.get();
        let preparing = data.preview.is_some();
        let (tracks, cursor) =
            data.preview.as_ref().map_or((&data.tracks, data.cursor), |p| (&p.tracks, p.cursor));
        let same = !preparing
            && live.target.is_some()
            && live.queue_version.as_ref() == Some(&data.version)
            && live.queue_index == Some(data.cursor as u64);
        let edit = Edit::of(&live).filter(|_| same);
        let fixed = protected_through(&live);
        let next = live.pending.is_none();
        self.count.set(tr_format!("{} 首", "{} tracks", tracks.len()));
        self.status.set(if preparing {
            tr("準備中，暫時無法變更佇列。", "Preparing. Queue changes are temporarily unavailable.").into()
        } else if tracks.is_empty() {
            tr("佇列還沒有歌曲。", "Your queue is empty.").into()
        } else if tracks.iter().any(|track| !playable(track)) {
            tr("部分歌曲無法在此播放。", "Some tracks cannot play here.").into()
        } else {
            String::new()
        });
        let (page, shown) = (self.clone(), data.clone());
        list.show(move || {
            let tracks = shown.preview.as_ref().map_or(&shown.tracks, |p| &p.tracks);
            let last = tracks.len().saturating_sub(1);
            let rows = tracks.iter().enumerate().map(|(index, track)| {
                let row = page.row(&shown, index, track);
                let mut moves = Vec::new();
                if next && playable(track) && index > shown.cursor + 1 {
                    moves.push(true);
                }
                if index < last {
                    moves.push(false);
                }
                match edit.clone().filter(|_| index as u64 > fixed && !moves.is_empty()) {
                    Some(at) => page.upcoming(row, index, at, moves),
                    None => row,
                }
            });
            rows.collect_view()
        });
        if let Some(receipt) = &receipt {
            let rows = list.parent.children();
            let after = rows.item(receipt.index as u32 + 1);
            let _ = list.parent.insert_before(&receipt.controls, after.as_deref());
        }
        let rows = find_all(&list.parent, "[data-queue-index]");
        if self.first.get() && !rows.is_empty() {
            if let Some(playing) = rows.get(cursor) {
                self.root.set_scroll_top((playing.offset_top() - self.root.client_height() / 3).max(0));
            }
            self.first.set(false);
        }
        if let Some(row) = row.and_then(|index| rows.get(index.parse::<usize>().ok()?)) {
            focus(row);
        }
        if let Some(index) = more.and_then(|index| index.parse().ok()) {
            self.focus_more(index);
        }
    }

    fn row(self: &Rc<Self>, data: &Rc<QueueSnapshot>, index: usize, track: &Value) -> AnyView {
        let text = |key: &str| track[key].as_str().unwrap_or_default().to_owned();
        let title = Some(text("title"))
            .filter(|title| !title.is_empty())
            .unwrap_or_else(|| tr("無標題", "Untitled").into());
        let preparing = data.preview.is_some();
        let enabled = !preparing && playable(track);
        let current = index == data.preview.as_ref().map_or(data.cursor, |p| p.cursor);
        let label = if preparing { tr("準備中", "Preparing") } else { tr("目前", "Current") };
        let cover = RwSignal::new(Some(artwork(track).to_owned()).filter(|url| !url.is_empty()));
        let picture = move || {
            match cover.get() {
            Some(url) => view! {
                <img alt="" loading="lazy" referrerpolicy="no-referrer" src=url on:error=move |_| cover.set(None)/>
            }
            .into_any(),
            None => "♪".into_any(),
        }
        };
        let (page, cursor, version) = (self.clone(), data.cursor as u64, data.version.clone());
        let jump = move |event: MouseEvent| {
            if enabled {
                page.jump(&event, Intent::Jump { index, cursor, version: version.clone() });
            }
        };
        view! {
            <button type="button" data-queue-index=index.to_string() disabled=!enabled
                aria-current=current.then_some("true") on:click=jump>
                <small>{(index + 1).to_string()}</small><span>{picture}</span>
                <span><strong>{title}</strong><small>{text("artist")}</small></span>
                {current.then(|| view! { <small>{label}</small> })}
            </button>
        }
        .into_any()
    }

    fn jump(self: &Rc<Self>, event: &MouseEvent, intent: Intent) {
        let row = closest::<HtmlElement>(event, "[data-queue-index]");
        if self.closed.get() || !row.is_some_and(|row| row.is_connected()) {
            return;
        }
        // A shorter queue can put another row under this finger. Ignore only a quick
        // second tap on the same spot.
        let repeated = self.receipt.borrow().as_ref().is_some_and(|receipt| {
            let (x, y) = crate::dom::point(event);
            let (x, y) = (x - receipt.x, y - receipt.y);
            event.detail() > 0 && self.app.host.now() - receipt.at.get() < 400.0 && x.hypot(y) < 16.0
        });
        if repeated {
            return;
        }
        let action = self.action.get() + 1;
        self.action.set(action);
        self.clear_receipt();
        self.status.set(String::new());
        let page = self.clone();
        leptos::task::spawn_local(async move {
            let result = page.app.edit_queue(intent).await;
            if let (Err(error), false, true) = (result, page.closed.get(), action == page.action.get()) {
                page.status.set(if error == IntentError::Conflict {
                    tr("佇列已變更，請重新選擇。", "The queue changed. Select again.").into()
                } else {
                    tr("播放結果尚未確認，請查看現播。", "Check Now playing to confirm playback.").into()
                });
            }
        });
    }

    /// A row that can move, with its menu. `moves` lists "play next" as true.
    fn upcoming(self: &Rc<Self>, row: AnyView, index: usize, at: Edit, moves: Vec<bool>) -> AnyView {
        let expanded = RwSignal::new(false);
        let page = self.clone();
        let toggle = move |event: MouseEvent| {
            let Some(more) = closest::<HtmlElement>(&event, "[data-queue-more]") else { return };
            let open = expanded.get_untracked();
            page.close_menu();
            page.clear_receipt();
            let Some(wrap) = more.parent_element().filter(|_| !open) else { return };
            let slot = Slot::new(wrap.unchecked_into());
            let (owner, at, moves, opener) = (page.clone(), at.clone(), moves.clone(), more.clone());
            slot.show(move || owner.moves(index, at, moves, opener));
            expanded.set(true);
            if let Some(controls) = try_find::<HtmlElement>(&slot.parent, ".q-moves") {
                if let Some(first) = try_find::<HtmlElement>(&controls, "button") {
                    focus(&first);
                }
                scroll_nearest(&controls);
            }
            page.menu.replace(Some(OpenMenu { slot, more, expanded }));
        };
        view! {
            <div class="q-row">{row}
                <button type="button" data-queue-more=index.to_string() aria-label=tr_format!("更多，第 {} 首", "More options for track {}", index + 1)
                    aria-expanded=move || expanded.get().to_string() on:click=toggle>"⋯"</button>
            </div>
        }
        .into_any()
    }

    fn moves(self: &Rc<Self>, index: usize, at: Edit, moves: Vec<bool>, more: HtmlElement) -> AnyView {
        let (disabled, chosen) = (RwSignal::new(false), Rc::new(Cell::new(false)));
        let option = |next: bool| {
            let text = RwSignal::new(
                if next {
                    tr("下一首播放", "Play next")
                } else {
                    tr("移到佇列末尾", "Move to end of queue")
                }
                .to_owned(),
            );
            let (page, at, more, chosen) = (self.clone(), at.clone(), more.clone(), chosen.clone());
            let choose = move |event: MouseEvent| {
                let Some(controls) = closest::<HtmlElement>(&event, ".q-moves") else { return };
                if page.closed.get() || !controls.is_connected() || chosen.replace(true) {
                    return;
                }
                page.action.set(page.action.get() + 1);
                let (x, y) = crate::dom::point(&event);
                let receipt = Rc::new(Receipt { index, controls, x, y, at: Cell::new(page.app.host.now()) });
                page.receipt.replace(Some(receipt.clone()));
                disabled.set(true);
                focus(&more);
                let (page, at) = (page.clone(), at.clone());
                let intent =
                    if next { Intent::MoveNext { index, at } } else { Intent::MoveEnd { index, at } };
                leptos::task::spawn_local(async move {
                    let said = match page.app.edit_queue(intent).await {
                        Ok(_) => {
                            let result = if next {
                                tr("已移到下一首", "Moved to play next")
                            } else {
                                tr("已移到佇列末尾", "Moved to end of queue")
                            };
                            let looping = next && page.app.playback.get().repeat == Some(Repeat::One);
                            let note = if looping {
                                tr("單曲循環中", "Repeat one is on").into()
                            } else {
                                tr_format!("（原第 {} 首）", "(originally track {})", index + 1)
                            };
                            format!("{result}\n{note}")
                        }
                        Err(IntentError::PendingQueue) => {
                            tr("換曲中，請稍後重新選擇。", "Switching tracks. Select again in a moment.")
                                .into()
                        }
                        Err(IntentError::Conflict) => {
                            tr("佇列已變更，請重新選擇。", "The queue changed. Select again.").into()
                        }
                        Err(_) => tr(
                            "移動結果尚未確認，請重新核對佇列。",
                            "Move unconfirmed. Check the queue again.",
                        )
                        .into(),
                    };
                    text.try_set(said);
                    receipt.at.set(page.app.host.now());
                });
            };
            view! {
                <button type="button" aria-live="polite" disabled=move || disabled.get() on:click=choose>
                    {move || text.get()}</button>
            }
        };
        view! { <div class="q-moves">{moves.into_iter().map(option).collect_view()}</div> }.into_any()
    }
}
