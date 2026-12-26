//! Lyrics of the audible song, in place of the cover or over the whole page.
//!
//! Both views share one list, one clock and one reading position. Nothing is read
//! while the lyrics are closed.

use crate::app::App;
use crate::dom::{
    find, focus, listen, local_storage, mount, prefers_reduced_motion, save_local, Listener, Mounted,
};
use crate::host::BrowserHost;
use leptos::prelude::*;
use remote_core::contract::{Phase, Snapshot};
use remote_core::io::{AbortHandle, Host, Request};
use remote_core::json::parse;
use remote_core::language::tr;
use remote_core::lyrics::{advance_label, follow, parse as parse_lyrics, saved_advance, Lyrics, MAX_ADVANCE};
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use wasm_bindgen::JsCast;
use web_sys::{
    HtmlButtonElement, HtmlDialogElement, HtmlElement, KeyboardEvent, ScrollBehavior, ScrollToOptions,
};

const KEY: &str = "extreme.lyrics.advanceMs";

pub struct LyricsPanel {
    host: Rc<BrowserHost>,
    app: Weak<App>,
    repaint: Rc<dyn Fn()>,
    place: HtmlElement,
    button: HtmlElement,
    label: HtmlElement,
    cover: HtmlElement,
    view: HtmlElement,
    modal: HtmlDialogElement,
    heading: HtmlElement,
    expand: HtmlElement,
    resume: HtmlElement,
    timing: HtmlElement,
    advance: Cell<i32>,
    owner: RefCell<Option<String>>,
    /// The song whose lyrics are shown or on their way.
    current: RefCell<Option<String>>,
    job: RefCell<Option<Rc<AbortHandle>>>,
    stamps: RefCell<Option<Vec<f64>>>,
    active: Cell<Option<usize>>,
    content: RefCell<Option<Mounted>>,
    listeners: RefCell<Vec<Listener>>,
}

impl LyricsPanel {
    pub fn new(app: &Rc<App>, panel: &HtmlElement, repaint: Rc<dyn Fn()>) -> Rc<Self> {
        let part = |css: &str| find::<HtmlElement>(panel, css);
        let this = Rc::new(Self {
            host: app.host.clone(),
            app: Rc::downgrade(app),
            repaint,
            place: app.panel.clone(),
            button: part(".np-lyrics-toggle"),
            label: part(".np-lyrics-toggle span"),
            cover: part(".np-cover"),
            view: part(".np-lyrics"),
            modal: find(panel, ".np-lyrics-modal"),
            heading: part(".np-lyrics-modal small"),
            expand: part(".np-expand"),
            resume: part(".np-follow"),
            timing: part(".np-timing"),
            advance: Cell::new(saved_advance(local_storage(KEY).as_deref())),
            owner: RefCell::default(),
            current: RefCell::default(),
            job: RefCell::default(),
            stamps: RefCell::default(),
            active: Cell::new(None),
            content: RefCell::default(),
            listeners: RefCell::default(),
        });
        let on = |target: &web_sys::EventTarget, kind, run: fn(&Rc<Self>, &web_sys::Event)| {
            let weak = Rc::downgrade(&this);
            listen(target, kind, move |event| {
                if let Some(this) = weak.upgrade() {
                    run(&this, &event);
                }
            })
        };
        let listeners = vec![
            on(&part(".np-earlier"), "click", |this, _| this.adjust(100)),
            on(&part(".np-later"), "click", |this, _| this.adjust(-100)),
            on(&this.expand, "click", |this, _| this.resize(true)),
            on(&part(".np-collapse"), "click", |this, _| this.resize(false)),
            on(&this.modal, "close", |this, _| {
                if !this.modal.open() && this.modal.contains(Some(&this.view)) {
                    this.resize(false);
                }
            }),
            on(&this.view, "wheel", |this, _| this.manual()),
            on(&this.view, "touchmove", |this, _| this.manual()),
            on(&this.view, "keydown", |this, event| {
                let key = event.unchecked_ref::<KeyboardEvent>().key();
                if matches!(key.as_str(), "ArrowUp" | "ArrowDown" | "PageUp" | "PageDown" | "End" | "Home") {
                    this.manual();
                }
            }),
            on(&this.resume, "click", |this, _| {
                this.resume.set_hidden(true);
                focus(&this.view);
                this.center(false);
            }),
        ];
        this.listeners.replace(listeners);
        this.show_timing();
        this
    }

    pub fn open(&self) -> bool {
        !self.view.hidden()
    }

    fn account(&self) -> Option<String> {
        self.app.upgrade()?.catalog.borrow().account()
    }

    fn show_timing(&self) {
        let ms = self.advance.get();
        find::<HtmlElement>(&self.timing, "output").set_text_content(Some(&advance_label(ms)));
        find::<HtmlButtonElement>(&self.timing, ".np-earlier").set_disabled(ms >= MAX_ADVANCE);
        find::<HtmlButtonElement>(&self.timing, ".np-later").set_disabled(ms <= -MAX_ADVANCE);
    }

    fn adjust(&self, step: i32) {
        let ms = (self.advance.get() + step).clamp(-MAX_ADVANCE, MAX_ADVANCE);
        self.advance.set(ms);
        save_local(KEY, &ms.to_string());
        self.show_timing();
        (self.repaint)();
    }

    fn line(&self, index: Option<usize>) -> Option<HtmlElement> {
        self.view.children().item(index? as u32)?.dyn_into().ok()
    }

    fn center(&self, smooth: bool) {
        let Some(line) = self.line(self.active.get()) else { return };
        let top =
            f64::from(line.offset_top()) - f64::from(self.view.client_height() - line.offset_height()) / 2.0;
        let options = ScrollToOptions::new();
        options.set_top(top);
        let smooth = smooth && !prefers_reduced_motion();
        options.set_behavior(if smooth { ScrollBehavior::Smooth } else { ScrollBehavior::Instant });
        self.view.scroll_to_with_scroll_to_options(&options);
    }

    fn resize(&self, enlarge: bool) {
        let room = || f64::from((self.view.scroll_height() - self.view.client_height()).max(1));
        let part = f64::from(self.view.scroll_top()) / room();
        if enlarge {
            let _ = self.modal.insert_before(&self.view, Some(&self.resume));
            let _ = self.modal.show_modal();
        } else {
            if self.modal.open() {
                self.modal.close();
            }
            let _ = self.cover.after_with_node_1(&self.view);
            self.resume.set_hidden(true);
        }
        if self.stamps.borrow().is_some() {
            self.center(false);
        } else {
            self.view.set_scroll_top((part * room()) as i32);
        }
    }

    /// The listener scrolled on their own.
    fn manual(&self) {
        if self.modal.open() && self.stamps.borrow().is_some() {
            self.resume.set_hidden(false);
        }
    }

    fn clear(&self) {
        let job = self.job.take();
        if let Some(job) = job {
            job.abort();
        }
        self.timing.set_hidden(true);
        self.resume.set_hidden(true);
        self.current.take();
        self.stamps.take();
        self.active.set(None);
        let content = self.content.take();
        drop(content);
        let _ = self.view.remove_attribute("aria-busy");
        self.view.set_scroll_top(0);
    }

    /// Forget the words while the phone is locked. The open view stays open.
    pub fn suspend(&self) {
        self.clear();
    }

    pub fn close(&self) {
        if !self.open() {
            return;
        }
        if self.modal.contains(Some(&self.view)) {
            self.resize(false);
        }
        self.expand.set_hidden(true);
        self.heading.set_text_content(None);
        self.clear();
        self.owner.take();
        self.view.set_hidden(true);
        self.cover.set_hidden(false);
        self.label.set_text_content(Some(tr("歌詞", "Lyrics")));
        let _ = self.button.set_attribute("aria-expanded", "false");
    }

    /// Mark the line at `position` seconds. Returns the time until the next one.
    pub fn follow(&self, position: Option<f64>, playing: bool) -> u32 {
        let (line, delay, since) = {
            let stamps = self.stamps.borrow();
            let (Some(stamps), Some(position)) = (stamps.as_ref(), position) else { return 250 };
            let at = position * 1000.0 + f64::from(self.advance.get());
            let (line, delay) = follow(stamps, at);
            (line, delay, line.map_or(0.0, |line| at - stamps[line]))
        };
        let last = self.active.get();
        if line == last {
            return delay;
        }
        let next = last.is_some_and(|last| line == Some(last + 1));
        if let Some(old) = self.line(last) {
            let _ = old.remove_attribute("aria-current");
        }
        self.active.set(line);
        match self.line(line) {
            Some(line) => {
                let _ = line.set_attribute("aria-current", "true");
                if self.resume.hidden() {
                    self.center(playing && next && since < 300.0);
                }
            }
            None => self.view.set_scroll_top(0),
        }
        delay
    }

    fn show<N: IntoView + 'static>(&self, content: impl FnOnce() -> N + 'static)
    where
        N::State: 'static,
    {
        let old = self.content.take();
        drop(old);
        self.content.replace(Some(mount(&self.view, content)));
    }

    fn note(&self, text: &'static str, retry: bool) {
        self.show(move || {
            view! { <p role="status">{text}</p> {retry.then(|| view! { <button type="button">{tr("重試", "Retry")}</button> })} }
        });
    }

    fn load(self: &Rc<Self>, id: &str) {
        let job = Rc::new(AbortHandle::new());
        self.job.replace(Some(job.clone()));
        let _ = self.view.set_attribute("aria-busy", "true");
        self.note(tr("載入歌詞…", "Loading lyrics…"), false);
        let request = Request::get(format!("/tidal/lyrics/{id}"), 8000, job.signal());
        let (this, reply) = (self.clone(), self.host.request(request));
        leptos::task::spawn_local(async move {
            let reply = reply.await;
            let owner = this.owner.borrow().clone();
            if job.signal().aborted() || this.account() != owner {
                return;
            }
            let own = |r: &remote_core::io::Response| {
                r.ok() && r.header("X-Tidal-Library-Account") == owner.as_deref()
            };
            let words = reply.ok().filter(own).and_then(|r| parse_lyrics(&parse(&r.text).ok()?));
            let _ = this.view.remove_attribute("aria-busy");
            match words {
                Some(Lyrics::Synced(lines)) => {
                    let (stamps, words): (Vec<f64>, Vec<String>) = lines.into_iter().unzip();
                    this.show(move || {
                        words.into_iter().map(|line| view! { <div>{line}</div> }).collect_view()
                    });
                    this.stamps.replace(Some(stamps));
                    this.timing.set_hidden(false);
                    (this.repaint)();
                }
                Some(Lyrics::Plain(words)) => this.show(move || view! { <div>{words}</div> }),
                Some(Lyrics::Missing) => this.note(tr("此曲沒有歌詞", "No lyrics for this track"), false),
                None => this.note(tr("歌詞暫時無法載入", "Lyrics temporarily unavailable"), true),
            }
        });
    }

    pub fn update(self: &Rc<Self>, s: &Snapshot) {
        let account = self.account();
        let allowed = account.is_some() && s.tidal() && !matches!(s.phase, Phase::Idle | Phase::Error);
        // A song still being prepared never replaces the words of the one that is heard.
        let numeric = |id: &&String| (1..=20).contains(&id.len()) && id.bytes().all(|c| c.is_ascii_digit());
        let id = s.track_id.as_ref().filter(|_| allowed && s.phase.active()).filter(numeric);
        let covered = self.place.has_attribute("data-mini");
        if !allowed || account != *self.owner.borrow() || self.host.hidden() || covered {
            self.close();
        }
        self.button.set_hidden(id.is_none() && !self.open());
        if !self.open() {
            return;
        }
        let title = s.track.as_ref().and_then(|t| t.title.as_deref()).unwrap_or_default();
        self.heading.set_text_content(Some(title));
        if id == self.current.borrow().as_ref() && self.content.borrow().is_some() {
            return;
        }
        self.clear();
        self.current.replace(id.cloned());
        match id {
            Some(id) => self.load(id),
            None => self.note(tr("等待播放…", "Waiting for playback…"), false),
        }
    }

    pub fn toggle(self: &Rc<Self>, s: &Snapshot) {
        if self.open() {
            return self.close();
        }
        self.owner.replace(self.account());
        self.view.set_hidden(false);
        self.expand.set_hidden(false);
        self.cover.set_hidden(true);
        self.label.set_text_content(Some(tr("封面", "Cover art")));
        let _ = self.button.set_attribute("aria-expanded", "true");
        self.update(s);
    }

    pub fn retry(self: &Rc<Self>, s: &Snapshot) {
        focus(if self.modal.open() { &self.view } else { &self.button });
        self.clear();
        self.update(s);
    }
}
