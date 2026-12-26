//! Now playing, and the small player under every other page.

use crate::app::{App, Entry};
use crate::artwork::Cover;
use crate::dom::{closest, find, focus, listen, mount, try_find, Listener, Mounted};
use crate::hearts::HeartButton;
use crate::lyrics::LyricsPanel;
use leptos::prelude::*;
use remote_core::catalog::Route;
use remote_core::contract::{IntentError, Pending, PendingTarget, Phase, Repeat, Snapshot};
use remote_core::favorites::Heart;
use remote_core::format::{clock, selection_notice};
use remote_core::io::{Host, Timer};
use remote_core::language::tr;
use remote_core::listen::Subscription;
use remote_core::playback::Mode;
use remote_core::tr_format;
use remote_core::transport::Action;
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use wasm_bindgen::JsCast;
use web_sys::{Event, HtmlButtonElement, HtmlElement, KeyboardEvent, MouseEvent, PointerEvent};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Control {
    Queue,
    Shuffle,
    Repeat,
    Prev,
    Next,
    Pause,
    Resume,
    Now,
}

use Control::{Next, Now, Pause, Prev, Queue, Resume, Shuffle};

impl Control {
    fn read(name: &str) -> Option<Self> {
        let all = [Queue, Shuffle, Self::Repeat, Prev, Next, Pause, Resume, Now];
        all.into_iter().find(|control| control.name() == name)
    }

    fn name(self) -> &'static str {
        match self {
            Queue => "queue",
            Shuffle => "shuffle",
            Self::Repeat => "repeat",
            Prev => "prev",
            Next => "next",
            Pause => "pause",
            Resume => "resume",
            Now => "now",
        }
    }

    fn label(self) -> &'static str {
        match self {
            Queue => tr("接下來", "Up next"),
            Shuffle => tr("隨機播放", "Shuffle"),
            Self::Repeat => tr("重複播放", "Repeat"),
            Prev => tr("上一首", "Previous"),
            Next => tr("下一首", "Next"),
            Pause => tr("暫停", "Pause"),
            Resume => tr("繼續播放", "Resume"),
            Now => tr("回到現播", "Back to now playing"),
        }
    }

    fn path(self) -> &'static str {
        match self {
            Queue => "M3 5h18M3 11h12M3 17h7M16 15l5 3-5 3z",
            Shuffle => "M3 6h2c6 0 8 12 13 12h3m-3-3 3 3-3 3M3 18h2c2 0 3-1 5-4m4-5q2-3 4-3h3m-3-3 3 3-3 3",
            Self::Repeat => "M4 13V9q0-3 3-3h13l-3-3m3 3-3 3m3 2v4q0 3-3 3H4l3-3m-3 3 3 3",
            Prev => "M4 4h3v16H4zM19 4 7 12l12 8z",
            Next => "M20 4h-3v16h3zM5 4l12 8-12 8z",
            Pause => {
                "M5.5 4.5Q5.5 3 7 3h1.5Q10 3 10 4.5v15Q10 21 8.5 21H7q-1.5 0-1.5-1.5zm8.5 0Q14 3 15.5 3H17q1.5 0 1.5 1.5v15Q18.5 21 17 21h-1.5Q14 21 14 19.5Z"
            }
            Resume => "M6 4.9q0-2 1.8-1l11.6 7.05q1.7 1.05 0 2.1L7.8 20.1q-1.8 1-1.8-1z",
            Now => "",
        }
    }

    /// Commands, as opposed to links to another page.
    fn commands(self) -> bool {
        !matches!(self, Queue | Now)
    }
}

fn pending_status(s: &Snapshot, pending: &Pending) -> String {
    let key = pending.activity.as_deref().or(pending.stage.as_deref()).unwrap_or_default();
    let mut label = match key {
        "resolve" => tr("取得音源中", "Fetching source"),
        "download" | "downloading" => tr("下載中", "Downloading"),
        "read" => tr("讀取中", "Reading"),
        "decode" | "decoding" => tr("解碼中", "Decoding"),
        "waiting_for_stop" => tr("等待切換", "Waiting to switch"),
        "loading" => tr("載入中", "Loading"),
        _ => tr("準備中", "Preparing"),
    }
    .to_owned();
    if let (Some(percent), "download" | "downloading") = (pending.percent, key) {
        label += &format!(" {percent}%");
    }
    // An older host can keep one song audible while it prepares the next. Only then does
    // the status need a name.
    let number = |title: &str| {
        let digits = title.strip_prefix('#').unwrap_or(title);
        !digits.is_empty() && digits.bytes().all(|c| c.is_ascii_digit())
    };
    let other =
        pending.title.as_deref().filter(|t| s.track_id.as_deref() != Some(&pending.track_id) && !number(t));
    other.map_or(label.clone(), |title| format!("{label} · {title}"))
}

fn phase_label(phase: Phase) -> &'static str {
    match phase {
        Phase::Playing => tr("現正播放", "Now playing"),
        Phase::Paused => tr("已暫停", "Paused"),
        Phase::Preparing => tr("正在準備", "Preparing"),
        Phase::Idle => tr("尚未播放", "Idle"),
        Phase::Error => tr("播放失敗", "Playback failed"),
        Phase::Confirming => tr("等待確認播放狀態", "Checking playback status"),
    }
}

/// Drop the `#123 ` a notice names its song by.
fn without_ids(notice: &str) -> String {
    let words = notice.split(' ').filter(|word| {
        !word.strip_prefix('#').is_some_and(|id| !id.is_empty() && id.bytes().all(|c| c.is_ascii_digit()))
    });
    words.collect::<Vec<_>>().join(" ")
}

/// Whether the host would take this command for what is shown.
fn ready(s: &Snapshot, control: Option<Control>) -> bool {
    if !s.tidal() || s.target.is_none() || s.version.is_none() {
        return false;
    }
    if let (Some(pending), Some(Pause | Resume | Prev | Next)) = (&s.pending, control) {
        let PendingTarget::Target(target) = &s.pending_target else { return false };
        let stage = matches!(pending.stage.as_deref(), Some("downloading" | "waiting_for_stop" | "decoding"));
        if pending.autoplay.is_none() || !stage {
            return false;
        }
        if s.phase == Phase::Preparing {
            return s.target.as_ref() == Some(target) && s.track_id.as_ref() == Some(&pending.track_id);
        }
    }
    s.phase.active()
}

fn can_seek(s: &Snapshot) -> bool {
    ready(s, None) && s.can_seek == Some(true) && s.duration.is_some_and(|d| d > 0.0) && s.position.is_some()
}

fn epoch(s: &Snapshot) -> Option<&str> {
    s.version.as_ref().map(|v| v.epoch.as_str())
}

/// Whether both show the same playback of the same host.
fn same_playback(a: &Snapshot, b: &Snapshot) -> bool {
    a.target == b.target && epoch(a) == epoch(b)
}

fn toggle(s: &Snapshot) -> Control {
    let starting = s.pending.as_ref().is_some_and(|p| p.autoplay == Some(true));
    if s.phase == Phase::Playing || starting {
        Pause
    } else {
        Resume
    }
}

/// Everything on the player except the moving time.
#[derive(Clone, Default, PartialEq)]
struct Face {
    playing: bool,
    status: String,
    title: String,
    line: String,
    artist: Option<String>,
    album: Option<String>,
    artist_open: bool,
    album_open: bool,
    cover_open: bool,
    codec: String,
    quality: String,
    live: bool,
    pause: bool,
    unsupported: bool,
    seekable: bool,
    queue: bool,
    ready: [bool; 5],
    shuffle: Option<bool>,
    repeat: Option<&'static str>,
}

const DECK: [Control; 5] = [Shuffle, Prev, Resume, Next, Control::Repeat];

impl Face {
    fn of(s: &Snapshot) -> Self {
        let tidal = s.tidal();
        let track = s.track.as_ref();
        let name =
            |read: fn(&remote_core::contract::Track) -> &Option<String>| track.and_then(|t| read(t).clone());
        let mut details = Vec::new();
        if !s.live {
            details.extend(s.pending.as_ref().map(|pending| pending_status(s, pending)));
            let notice = without_ids(&selection_notice(s.failed_selection.as_ref(), s.last_skip.as_ref()));
            details.extend(Some(notice).filter(|notice| !notice.is_empty()));
        }
        let detailed = !details.is_empty();
        let status = match detailed {
            true => details.join(" · "),
            false if s.live => tr("直播", "Live").into(),
            false => phase_label(s.phase).to_owned(),
        };
        let artist = name(|t| &t.artist);
        let quiet = !s.live && s.phase.active();
        let line = [artist.as_deref(), (!quiet).then_some(status.as_str())];
        let line = line.into_iter().flatten().collect::<Vec<_>>().join(" · ");
        let own = s.pending.as_ref().filter(|p| s.track_id.as_ref() == Some(&p.track_id));
        let title = name(|t| &t.title).or_else(|| own.and_then(|p| p.title.clone()));
        let missing =
            if s.pending.is_some() { "…" } else { tr("未提供曲名", "Track title unavailable") };
        let quality = s.source_quality.as_ref().map(|q| {
            let parts = [
                q.bit_depth.map(|depth| format!("{depth} bit")),
                q.bitrate_kbps.map(|rate| format!("{rate} kbps")),
                q.rate.map(|rate| format!("{} kHz", rate as f64 / 1000.0)),
            ];
            parts.into_iter().flatten().collect::<Vec<_>>().join(" · ")
        });
        let incomplete = s.target.is_none() || s.repeat.is_none() || s.shuffle.is_none() || !can_seek(s);
        let control = |control| {
            let mode = match control {
                Shuffle => s.shuffle.is_some(),
                Control::Repeat => s.repeat.is_some(),
                _ => true,
            };
            ready(s, Some(if control == Resume { toggle(s) } else { control })) && mode
        };
        Self {
            playing: s.phase == Phase::Playing,
            title: title.unwrap_or_else(|| missing.into()),
            line: if detailed { status.clone() } else { line },
            status,
            artist_open: tidal && track.is_some_and(|t| t.artist_id.is_some()),
            album_open: tidal && track.is_some_and(|t| t.album_id.is_some()),
            cover_open: tidal && track.is_some_and(|t| t.album_id.is_some()),
            artist,
            album: name(|t| &t.album),
            codec: s
                .source_quality
                .as_ref()
                .map_or_else(|| tr("音源規格未知", "Unknown source format").into(), |q| q.codec.clone()),
            quality: quality.unwrap_or_default(),
            live: s.live,
            pause: toggle(s) == Pause,
            unsupported: s.live
                || !(s.pending.is_some()
                    || s.source.is_none()
                    || (tidal && (!s.phase.active() || !incomplete))),
            seekable: can_seek(s),
            queue: tidal,
            ready: DECK.map(control),
            shuffle: s.shuffle,
            repeat: s.repeat.map(Repeat::as_str),
        }
    }
}

struct Drag {
    pointer: i32,
    on: Snapshot,
    duration: f64,
    value: f64,
}

struct Seeking {
    request: u64,
    position: f64,
    on: Snapshot,
}

/// A key held on a control, with what was shown when it went down.
struct Press {
    button: HtmlElement,
    key: String,
    control: Control,
    on: Snapshot,
}

pub struct Player {
    app: Weak<App>,
    host: Rc<crate::host::BrowserHost>,
    panel: HtmlElement,
    place: HtmlElement,
    slider: HtmlElement,
    face: RwSignal<Face>,
    position: RwSignal<Option<f64>>,
    duration: RwSignal<Option<f64>>,
    message: RwSignal<String>,
    switching: RwSignal<Option<&'static str>>,
    rendered: RefCell<Snapshot>,
    drag: RefCell<Option<Drag>>,
    seeking: RefCell<Option<Seeking>>,
    pressed: RefCell<Option<Snapshot>>,
    keyboard: RefCell<Option<Rc<Press>>>,
    opener: RefCell<Option<HtmlElement>>,
    revision: Cell<u64>,
    timer: RefCell<Option<Timer>>,
    notice: RefCell<Option<Timer>>,
    release: RefCell<Option<Timer>>,
    heart: Rc<HeartButton>,
    cover: Rc<Cover>,
    pub lyrics: Rc<LyricsPanel>,
    disposed: Cell<bool>,
    held: RefCell<Option<(Mounted, Vec<Listener>, Subscription)>>,
    this: Weak<Player>,
}

fn icon(path: impl Fn() -> &'static str + Send + 'static) -> impl IntoView {
    view! { <svg viewBox="0 0 24 24" aria-hidden="true"><path d=path/></svg> }
}

/// One transport control. `slot` is its place in the deck, None for the queue link.
fn control(which: Control, face: RwSignal<Face>, switching: RwSignal<Option<&'static str>>) -> impl IntoView {
    let slot = DECK.iter().position(|c| *c == which);
    let shown = move || if which == Resume && face.with(|f| f.pause) { Pause } else { which };
    let pressed = move || match which {
        Shuffle => Some(face.with(|f| f.shuffle == Some(true)).to_string()),
        Control::Repeat => Some(face.with(|f| matches!(f.repeat, Some("one" | "all"))).to_string()),
        _ => None,
    };
    let mode = move || match which {
        Shuffle => Some(face.with(|f| f.shuffle.map(|on| on.to_string()).unwrap_or_default())),
        Control::Repeat => Some(face.with(|f| f.repeat.unwrap_or_default().to_owned())),
        _ => None,
    };
    let label = move || match (which, face.with(|f| f.repeat)) {
        (Control::Repeat, Some("one")) => tr("單曲重複", "Repeat one"),
        (Control::Repeat, Some("all")) => tr("全部重複", "Repeat all"),
        _ => shown().label(),
    };
    let name = which.name();
    view! {
        <button type="button" data-control=move || shown().name() aria-label=label
            aria-pressed=pressed data-mode=mode
            aria-busy=move || (switching.get() == Some(name)).then_some("true")
            disabled=move || face.with(|f| slot.map_or(!f.queue, |slot| !f.ready[slot]))>
            {icon(move || shown().path())}
        </button>
    }
}

fn markup(
    face: RwSignal<Face>,
    position: RwSignal<Option<f64>>,
    duration: RwSignal<Option<f64>>,
    message: RwSignal<String>,
    switching: RwSignal<Option<&'static str>>,
    heart: &Rc<HeartButton>,
) -> impl IntoView {
    let elapsed = move || clock(position.get());
    let part = move || {
        let part = duration.get().filter(|d| *d > 0.0).map(|d| (position.get().unwrap_or(0.0) / d).min(1.0));
        format!("--played:{}%", part.unwrap_or(0.0) * 100.0)
    };
    let link = |text: Option<String>| text.unwrap_or_else(|| "—".into());
    let (artist, album) =
        (move || link(face.with(|f| f.artist.clone())), move || link(face.with(|f| f.album.clone())));
    view! {
        <div class="np">
            <div class="np-ambient" aria-hidden="true"></div>
            <section class="np-full" aria-label={tr("現播", "Now playing")}>
                <div class="np-heading">
                    <div class="np-status" role="status" data-playing=move || face.with(|f| f.playing).to_string()>
                        {move || face.with(|f| f.status.clone())}</div>
                    <button type="button" class="np-lyrics-toggle" aria-expanded="false" aria-controls="np-lyrics" hidden>
                        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16M4 10h11M4 15h16M4 20h8"/></svg>
                        <span>{tr("歌詞", "Lyrics")}</span>
                    </button>
                    <button type="button" class="np-expand" aria-label={tr("放大歌詞", "Expand lyrics")} aria-haspopup="dialog" hidden>
                        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 4h6v6m0-6-7 7M10 20H4v-6m0 6 7-7"/></svg>
                    </button>
                </div>
                <button type="button" class="np-cover" aria-label={tr("開啟專輯", "Open album")} disabled=move || face.with(|f| !f.cover_open)>
                    <span>{tr("無封面", "No artwork")}</span></button>
                <section id="np-lyrics" class="np-lyrics" aria-label={tr("歌詞", "Lyrics")} tabindex="0" hidden></section>
                <div class="np-line"><h1>{move || face.with(|f| f.title.clone())}</h1>
                    {heart.view(false)}{control(Queue, face, switching)}</div>
                <div class="np-by">
                    <button type="button" class="np-artist" aria-label=artist
                        disabled=move || face.with(|f| !f.artist_open)>{artist}</button>
                    <button type="button" class="np-album" aria-label=album
                        disabled=move || face.with(|f| !f.album_open)>{album}</button>
                </div>
                <button type="button" class="np-format" disabled=move || face.with(|f| f.live)>
                    <strong>{move || face.with(|f| f.codec.clone())}</strong>
                    <span>{move || face.with(|f| f.quality.clone())}</span></button>
                <div class="np-seek" role="slider" tabindex="0" aria-label={tr("播放位置", "Playback position")} aria-valuemin="0"
                    aria-disabled=move || face.with(|f| !f.seekable).to_string()
                    aria-valuetext=elapsed aria-valuenow=move || position.get().map(|p| p.floor().to_string())
                    aria-valuemax=move || duration.get().map(|d| d.to_string()) style=part>
                    <div class="np-track"></div>
                </div>
                <div class="np-times"><time>{elapsed}</time>
                    <span class="np-message" role="status">{move || message.get()}</span>
                    <time>{move || clock(duration.get())}</time></div>
                <div class="np-deck">{DECK.map(|c| control(c, face, switching)).collect_view()}</div>
            </section>
            <section class="np-mini" aria-label={tr("小播放器", "Mini player")}>
                <button type="button" class="np-summary" data-control="now" aria-label=Now.label()
                    aria-describedby="np-summary-text">
                    <span class="np-thumb" aria-hidden="true">"♪"</span>
                    <span id="np-summary-text"><b>{move || face.with(|f| f.title.clone())}</b>
                        <small>{move || face.with(|f| f.line.clone())}</small></span></button>
                {control(Queue, face, switching)}{control(Resume, face, switching)}
            </section>
            <dialog class="np-lyrics-modal" aria-labelledby="np-lyrics-label">
                <div class="np-lyrics-head">
                    <div><strong id="np-lyrics-label">{tr("歌詞", "Lyrics")}</strong><small></small></div>
                    <button type="button" class="np-collapse" aria-label={tr("縮小歌詞", "Collapse lyrics")} autofocus>"×"</button>
                </div>
                <button type="button" class="np-follow" hidden>{tr("回到目前歌詞", "Jump to current line")}</button>
                <div class="np-timing" role="group" aria-label={tr("歌詞時間", "Lyrics timing")} hidden>
                    <button type="button" class="np-later" aria-label={tr("歌詞延後 0.1 秒", "Delay lyrics by 0.1 seconds")}>{tr("延後", "Later")}</button>
                    <output aria-live="polite"></output>
                    <button type="button" class="np-earlier" aria-label={tr("歌詞提前 0.1 秒", "Advance lyrics by 0.1 seconds")}>{tr("提前", "Earlier")}</button>
                </div>
            </dialog>
            <div class="np-unsupported" hidden=move || face.with(|f| !f.unsupported)>{tr("部分播放操作暫不支援。", "Some playback controls are unavailable.")}</div>
        </div>
    }
}

impl Player {
    pub fn mount(app: &Rc<App>) -> Rc<Self> {
        let first = app.playback.get();
        let face = RwSignal::new(Face::of(&first));
        let (position, duration) = (RwSignal::new(None), RwSignal::new(None));
        let (message, switching) = (RwSignal::new(String::new()), RwSignal::new(None));
        let heart = HeartButton::new(&app.favorites, Heart::Track, "");
        let shown = {
            let heart = heart.clone();
            mount(&app.panel, move || markup(face, position, duration, message, switching, &heart))
        };
        let panel: HtmlElement = find(&app.panel, ".np");
        let player = Rc::new_cyclic(|this: &Weak<Player>| Self {
            app: Rc::downgrade(app),
            host: app.host.clone(),
            place: app.panel.clone(),
            slider: find(&panel, ".np-seek"),
            cover: Cover::new(
                find(&panel, ".np-cover"),
                find(&panel, ".np-thumb"),
                find(&panel, ".np-ambient"),
            ),
            lyrics: LyricsPanel::new(app, &panel, {
                let this = this.clone();
                Rc::new(move || {
                    if let Some(this) = this.upgrade() {
                        this.paint_now();
                    }
                })
            }),
            panel,
            face,
            position,
            duration,
            message,
            switching,
            rendered: RefCell::new(first),
            drag: RefCell::default(),
            seeking: RefCell::default(),
            pressed: RefCell::default(),
            keyboard: RefCell::default(),
            opener: RefCell::default(),
            revision: Cell::new(0),
            timer: RefCell::default(),
            notice: RefCell::default(),
            release: RefCell::default(),
            heart,
            disposed: Cell::new(false),
            held: RefCell::default(),
            this: this.clone(),
        });
        let listeners = player.listeners();
        let subscription = {
            let this = Rc::downgrade(&player);
            app.playback.subscribe(Rc::new(move |s| {
                if let Some(this) = this.upgrade() {
                    this.render(s.clone());
                }
            }))
        };
        player.held.replace(Some((shown, listeners, subscription)));
        player.render(app.playback.get());
        player
    }

    pub fn dispose(&self) {
        self.disposed.set(true);
        self.lyrics.close();
        self.timer.take();
        self.notice.take();
        self.release.take();
        self.cancel_drag();
        let held = self.held.take();
        drop(held);
    }

    fn listeners(self: &Rc<Self>) -> Vec<Listener> {
        let on = |target: &web_sys::EventTarget, kind, run: fn(&Rc<Player>, &Event)| {
            let this = Rc::downgrade(self);
            listen(target, kind, move |event| {
                if let Some(this) = this.upgrade() {
                    run(&this, &event);
                }
            })
        };
        vec![
            on(&self.slider, "pointerdown", Self::grab),
            on(&self.slider, "pointermove", |this, event| this.drag_to(event.unchecked_ref())),
            on(&self.slider, "pointerup", Self::drop_thumb),
            on(&self.slider, "pointercancel", Self::lose_thumb),
            on(&self.slider, "lostpointercapture", Self::lose_thumb),
            on(&self.slider, "keydown", Self::seek_key),
            on(&self.panel, "pointerdown", |this, event| {
                let on_control = closest::<HtmlElement>(event, "[data-control]").is_some();
                let shown = on_control.then(|| this.rendered.borrow().clone());
                this.pressed.replace(shown);
            }),
            on(&self.panel, "keydown", Self::key_down),
            on(&self.panel, "focusout", |this, _| drop(this.keyboard.take())),
            on(&window(), "blur", |this, _| drop(this.keyboard.take())),
            on(&document(), "keyup", Self::key_up),
            on(&self.panel, "click", Self::click),
        ]
    }

    fn snapshot(&self) -> Snapshot {
        let app = self.app.upgrade();
        app.map_or_else(|| self.rendered.borrow().clone(), |app| app.playback.get())
    }

    // Painting

    /// Repaint at `delay`, unless something else does first.
    fn later(&self, delay: u32) {
        let this = self.this.clone();
        let paint = move || {
            if let Some(this) = this.upgrade() {
                this.paint_now();
            }
        };
        let next = self.host.timer(delay, false, Rc::new(paint));
        let last = self.timer.replace(Some(next));
        drop(last);
    }

    pub fn paint_now(&self) {
        self.paint(self.snapshot());
    }

    /// Move the thumb and the times. Returns when they next change.
    fn progress(&self, s: &Snapshot) -> u32 {
        let drag = self.drag.borrow().as_ref().map(|d| d.value);
        let seeking = self.seeking.borrow().as_ref().map(|s| s.position);
        let still = drag.is_none() && seeking.is_none();
        let position = drag.or(seeking).or(s.position);
        let delay = self.lyrics.follow(position, still && s.phase == Phase::Playing);
        if self.position.get_untracked() != position {
            self.position.set(position);
        }
        if self.duration.get_untracked() != s.duration {
            self.duration.set(s.duration);
        }
        delay.min(250)
    }

    fn paint(&self, s: Snapshot) {
        self.timer.take();
        if self.host.hidden() || self.disposed.get() {
            return;
        }
        let lost =
            self.drag.borrow().as_ref().is_some_and(|drag| !can_seek(&s) || !same_playback(&drag.on, &s));
        if lost {
            self.cancel_drag();
        }
        if s.phase != self.rendered.borrow().phase {
            return self.render(s);
        }
        let playing = s.phase == Phase::Playing;
        if self.place.has_attribute("data-mini") {
            // The small player shows no time. Look again only when the song should end.
            if let (true, Some(position), Some(end)) = (playing, s.position, s.duration.filter(|d| *d > 0.0))
            {
                self.later(((end - position) * 1000.0).clamp(250.0, f64::from(i32::MAX)) as u32);
            }
            return;
        }
        let delay = self.progress(&s);
        let still = self.drag.borrow().is_none() && self.seeking.borrow().is_none();
        if still && playing && s.position.is_some() {
            self.later(delay);
        }
    }

    fn render(&self, s: Snapshot) {
        if self.host.hidden() || self.disposed.get() {
            return;
        }
        let moved = self.rendered.borrow().target != s.target;
        if moved {
            self.say("");
        }
        let gone = self.seeking.borrow().as_ref().is_some_and(|seeking| !same_playback(&seeking.on, &s));
        if gone {
            self.seeking.take();
        }
        self.rendered.replace(s.clone());
        self.cover.show(s.track.as_ref().and_then(|t| t.cover.as_deref()));
        self.lyrics.update(&s);
        let face = Face::of(&s);
        if self.face.with_untracked(|shown| *shown != face) {
            self.face.set(face);
        }
        self.heart.bind(s.track_id.as_deref().filter(|_| s.tidal()).unwrap_or_default());
        self.paint(s);
    }

    /// The player moved between the whole page and the small bar.
    pub fn place_changed(&self) {
        self.cancel_drag();
        self.render(self.snapshot());
    }

    pub fn visibility(&self) {
        self.keyboard.take();
        self.switching.set(None);
        self.seeking.take();
        self.timer.take();
        self.cancel_drag();
        if self.host.hidden() {
            self.lyrics.suspend();
        } else {
            self.render(self.snapshot());
        }
    }

    fn say(&self, text: &str) {
        let message = self.message;
        if message.with_untracked(|shown| shown != text) {
            message.set(text.to_owned());
        }
        let clear = move || message.set(String::new());
        let next = (!text.is_empty()).then(|| self.host.timer(3500, false, Rc::new(clear)));
        let last = self.notice.replace(next);
        drop(last);
    }

    // Commands

    fn send(&self, s: &Snapshot, control: Option<Control>, position: f64) {
        let Some(app) = self.app.upgrade() else { return };
        if self.host.hidden() || !ready(s, control) {
            return;
        }
        let request = self.revision.get() + 1;
        self.revision.set(request);
        // The mark belongs to this tap. Only a new state changes what the player shows.
        self.switching.set(control.filter(|c| matches!(c, Next | Prev)).map(Control::name));
        if control.is_none() {
            self.seeking.replace(Some(Seeking { request, position, on: s.clone() }));
            self.progress(s);
        }
        self.say("");
        let (Some(this), Some(target)) = (self.this.upgrade(), s.target.clone()) else { return };
        leptos::task::spawn_local(async move {
            let current = |this: &Player| request == this.revision.get();
            let playback = app.playback.clone();
            let done = match control {
                Some(Shuffle) => playback.toggle_mode(Mode::Shuffle).await.map(|_| {
                    let on = playback.get().shuffle;
                    on.map(|on| {
                        if on {
                            tr("已開啟隨機播放", "Shuffle on")
                        } else {
                            tr("已關閉隨機播放", "Shuffle off")
                        }
                    })
                }),
                Some(Control::Repeat) => playback.toggle_mode(Mode::Repeat).await.map(|_| {
                    playback.get().repeat.map(|repeat| match repeat {
                        Repeat::Off => tr("已關閉重複播放", "Repeat off"),
                        Repeat::All => tr("全部重複", "Repeat all"),
                        Repeat::One => tr("單曲重複", "Repeat one"),
                    })
                }),
                Some(command) => {
                    let action = match command {
                        Pause => Action::Pause,
                        Resume => Action::Resume,
                        Next => Action::Next,
                        _ => Action::Prev,
                    };
                    playback.send(action, &target).await.map(|_| None)
                }
                None => playback.send(Action::Seek(position), &target).await.map(|_| None),
            };
            if current(&this) {
                match done {
                    Ok(Some(message)) => this.say(message),
                    Ok(None) => {}
                    Err(IntentError::Conflict) => {
                        this.say(tr("播放已變更，請重新操作", "Playback changed. Try again."))
                    }
                    Err(_) => {
                        let what = control.map_or(tr("跳轉", "Seek"), Control::label);
                        this.say(&tr_format!("尚未確認{what}結果", "Could not confirm the result of {what}"));
                    }
                }
                this.switching.set(None);
            }
            let mine = this.seeking.borrow().as_ref().is_some_and(|seeking| seeking.request == request);
            if mine {
                this.seeking.take();
                if !this.disposed.get() {
                    this.paint_now();
                }
            }
        });
    }

    // The seek bar

    fn grab(self: &Rc<Self>, event: &Event) {
        let event: &PointerEvent = event.unchecked_ref();
        let s = self.snapshot();
        let shown = same_playback(&s, &self.rendered.borrow());
        let Some(duration) = s.duration.filter(|_| can_seek(&s) && shown) else { return };
        if self.drag.borrow().is_some() || event.button() != 0 {
            return;
        }
        let _ = self.slider.set_pointer_capture(event.pointer_id());
        self.drag.replace(Some(Drag { pointer: event.pointer_id(), on: s, duration, value: 0.0 }));
        self.timer.take();
        self.drag_to(event);
    }

    fn drag_to(&self, event: &PointerEvent) {
        {
            let mut drag = self.drag.borrow_mut();
            let Some(drag) = drag.as_mut().filter(|drag| drag.pointer == event.pointer_id()) else { return };
            let bar = self.slider.get_bounding_client_rect();
            let part = ((crate::dom::point(event).0 - bar.left()) / bar.width()).clamp(0.0, 1.0);
            drag.value =
                if part >= 1.0 { drag.duration } else { (part * drag.duration).round().min(drag.duration) };
        }
        let shown = self.rendered.borrow().clone();
        self.progress(&shown);
    }

    fn cancel_drag(&self) {
        let drag = self.drag.take();
        if let Some(drag) = drag.filter(|drag| self.slider.has_pointer_capture(drag.pointer)) {
            let _ = self.slider.release_pointer_capture(drag.pointer);
        }
    }

    fn drop_thumb(self: &Rc<Self>, event: &Event) {
        let event: &PointerEvent = event.unchecked_ref();
        if self.drag.borrow().as_ref().is_none_or(|drag| drag.pointer != event.pointer_id()) {
            return;
        }
        let s = self.snapshot();
        self.drag_to(event);
        let held = self.slider.has_pointer_capture(event.pointer_id());
        let value = {
            let drag = self.drag.borrow();
            drag.as_ref()
                .filter(|drag| held && can_seek(&s) && same_playback(&drag.on, &s))
                .map(|drag| drag.value)
        };
        self.cancel_drag();
        if let Some(value) = value {
            self.send(&s, None, value);
        }
        self.paint(s);
    }

    fn lose_thumb(self: &Rc<Self>, event: &Event) {
        let pointer = event.unchecked_ref::<PointerEvent>().pointer_id();
        let mine = self.drag.borrow().as_ref().is_some_and(|drag| drag.pointer == pointer);
        if mine {
            self.cancel_drag();
            self.paint_now();
        }
    }

    fn seek_key(self: &Rc<Self>, event: &Event) {
        let s = self.snapshot();
        let seeking = self.seeking.borrow().as_ref().map(|seeking| seeking.position);
        let at = seeking.or(s.position).unwrap_or(0.0);
        let end = s.duration.unwrap_or(0.0);
        let to = match event.unchecked_ref::<KeyboardEvent>().key().as_str() {
            "Home" => 0.0,
            "End" => end,
            "ArrowLeft" | "ArrowDown" => at - 5.0,
            "ArrowRight" | "ArrowUp" => at + 5.0,
            _ => return,
        };
        event.prevent_default();
        let shown = same_playback(&s, &self.rendered.borrow());
        if self.drag.borrow().is_none() && can_seek(&s) && shown {
            self.send(&s, None, to.min(end).max(0.0));
        }
    }

    // Buttons

    fn back(&self) {
        if let Some(app) = self.app.upgrade() {
            app.navigate(Entry::new(Route::Now));
        }
        let opener = self.opener.take().unwrap_or_else(|| find(&self.panel, ".np-cover"));
        let _ = opener.focus();
    }

    /// Enter clicks when it goes down and Space when it comes up. Either way the command
    /// belongs to what was shown when the key went down.
    fn key_down(self: &Rc<Self>, event: &Event) {
        let key_event: &KeyboardEvent = event.unchecked_ref();
        let Some(button) = closest::<HtmlElement>(event, "[data-control]") else { return };
        let control = button.get_attribute("data-control").and_then(|name| Control::read(&name));
        let Some(control) = control.filter(|control| control.commands()) else { return };
        let key = key_event.key();
        if key != " " && key != "Enter" {
            return;
        }
        if key_event.repeat() || self.keyboard.borrow().is_some() {
            event.prevent_default();
            return;
        }
        let on = self.rendered.borrow().clone();
        self.keyboard.replace(Some(Rc::new(Press { button, key, control, on })));
    }

    fn key_up(self: &Rc<Self>, event: &Event) {
        let key = event.unchecked_ref::<KeyboardEvent>().key();
        let press = self.keyboard.borrow().clone();
        let Some(press) = press.filter(|press| press.key == key) else {
            // A lost focus may have dropped the press. Its Space must not click after all.
            let control = closest::<HtmlElement>(event, "[data-control]");
            let name = control
                .filter(|c| self.panel.contains(Some(c)))
                .and_then(|c| c.get_attribute("data-control"));
            if key == " " && name.and_then(|name| Control::read(&name)).is_some_and(Control::commands) {
                event.prevent_default();
            }
            return;
        };
        if event.target().as_ref() != Some(press.button.as_ref()) {
            event.prevent_default();
            self.keyboard.take();
            return;
        }
        // Keep the press through the click the browser is about to make.
        let this = self.this.clone();
        let forget = move || {
            if let Some(this) = this.upgrade() {
                let mut keyboard = this.keyboard.borrow_mut();
                if keyboard.as_ref().is_some_and(|now| Rc::ptr_eq(now, &press)) {
                    keyboard.take();
                }
            }
        };
        let next = self.host.timer(0, false, Rc::new(forget));
        let last = self.release.replace(Some(next));
        drop(last);
    }

    fn click(self: &Rc<Self>, event: &Event) {
        let Some(button) = closest::<HtmlButtonElement>(event, "button").filter(|b| !b.disabled()) else {
            return;
        };
        let is = |css: &str| button.matches(css).unwrap_or(false);
        let inside = |css: &str| button.closest(css).ok().flatten().is_some();
        if is(".np-lyrics-toggle") {
            return self.lyrics.toggle(&self.snapshot());
        }
        if is(".np-expand, .np-collapse, .np-follow") || inside(".np-timing") || is("[data-favorite]") {
            return;
        }
        if inside(".np-lyrics") {
            return self.lyrics.retry(&self.snapshot());
        }
        if is(".np-format") {
            let options = web_sys::CustomEventInit::new();
            options.set_bubbles(true);
            if let Ok(open) = web_sys::CustomEvent::new_with_event_init_dict("open-signal", &options) {
                let _ = button.dispatch_event(&open);
            }
            return;
        }
        let control = button.get_attribute("data-control").and_then(|name| Control::read(&name));
        let Some(control) = control.filter(|control| *control != Queue) else {
            return self.open_link(&button, control);
        };
        if control == Now {
            return self.back();
        }
        let s = self.snapshot();
        let event: &MouseEvent = event.unchecked_ref();
        let pointer = event.detail() > 0;
        let press = self.keyboard.borrow().clone().filter(|_| !pointer);
        if let Some(press) = &press {
            if press.button != *button || press.control != control {
                return;
            }
        }
        let start = match press {
            Some(press) => press.on.clone(),
            None => {
                let pressed = self.pressed.borrow().clone().filter(|_| pointer);
                pressed.unwrap_or_else(|| self.rendered.borrow().clone())
            }
        };
        if !pointer {
            self.keyboard.take();
        }
        self.pressed.take();
        let autoplay = |s: &Snapshot| s.pending.as_ref().and_then(|p| p.autoplay);
        if same_playback(&s, &start)
            && s.phase == start.phase
            && s.pending_target == start.pending_target
            && autoplay(&s) == autoplay(&start)
        {
            self.send(&s, Some(control), 0.0);
        }
    }

    fn open_link(&self, button: &HtmlButtonElement, control: Option<Control>) {
        let Some(app) = self.app.upgrade() else { return };
        let track = self.rendered.borrow().track.clone();
        let id = |read: fn(remote_core::contract::Track) -> Option<String>| track.clone().and_then(read);
        let route = match control {
            Some(_) => Some(Route::Queue),
            None if button.matches(".np-artist").unwrap_or(false) => {
                id(|t| t.artist_id).map(|id| Route::Artist { id })
            }
            None => id(|t| t.album_id).map(|id| Route::Album { id }),
        };
        if button.closest(".np-full").ok().flatten().is_some() {
            self.opener.replace(Some(button.clone().unchecked_into()));
        }
        if let Some(route) = route {
            app.navigate(Entry::new(route));
        }
    }

    /// Escape gives up a held key, a drag, the lyrics, then the page the player opened.
    pub fn document_key(&self, event: &Event) {
        if event.unchecked_ref::<KeyboardEvent>().key() != "Escape" || event.default_prevented() {
            return;
        }
        let body = document().body().expect("a body");
        let dialog = try_find::<HtmlElement>(&body, "dialog[open]").is_some();
        if self.keyboard.take().is_some() {
        } else if self.drag.borrow().is_some() {
            self.cancel_drag();
            self.paint_now();
        } else if self.lyrics.open() && !dialog {
            self.lyrics.close();
            focus(&find::<HtmlElement>(&self.panel, ".np-lyrics-toggle"));
        } else if self.opener.borrow().is_some() && self.place.has_attribute("data-mini") && !dialog {
            self.back();
        } else {
            return;
        }
        event.prevent_default();
    }

    /// The song the host plays now, if it has a name for this kind of page.
    pub fn playing_name(s: &Snapshot, album: bool, id: &str) -> Option<String> {
        let track = s.track.as_ref().filter(|_| s.source.as_deref() == Some("tidal"))?;
        let (own, name) =
            if album { (&track.album_id, &track.album) } else { (&track.artist_id, &track.artist) };
        name.clone().filter(|_| own.as_deref() == Some(id))
    }
}
