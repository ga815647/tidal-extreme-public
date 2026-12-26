//! The settings dialog: the signal path, the boot mode, WARP and the page's own look.
//!
//! Each pane reads once when it opens. Only an unfinished boot check asks again, and
//! nothing here ever sends a playback command by itself.

use crate::advanced::Advanced;
use crate::app::App;
use crate::dom::{find, focus, is_active, listen, mount, Listener, Mounted};
use leptos::prelude::*;
use remote_core::contract::{Phase, Snapshot, Version};
use remote_core::io::{AbortHandle, AbortSignal, Host, Request, Timer};
use remote_core::json::safe_int;
use remote_core::launcher::{install_url, origin};
use remote_core::listen::Subscription;
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use wasm_bindgen::JsCast;
use web_sys::{HtmlDialogElement, HtmlElement, HtmlInputElement, MessageEvent};

const LAUNCHER: &str = "https://extreme-remote.ga815647.chatgpt.site";
const USB: &str = "/api/system/usb-urb";
const WARP: &str = "/api/settings/tidal-warp";
/// When an unfinished boot check is read again.
const RETRIES: [u32; 4] = [2000, 5000, 12000, 24000];

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Pane {
    Settings,
    Signal,
    Storage,
}

/// Login epoch, driver, device, and whether another device is selected.
type Device = (Option<String>, Option<String>, Option<String>, bool);

/// What the player reports about its signal path.
#[derive(Clone, Default, PartialEq)]
struct Path {
    label: String,
    name: String,
    status: &'static str,
    source: String,
    quality: String,
    output: String,
}

#[derive(Clone, Default, PartialEq)]
struct Boot {
    mode: String,
    label: &'static str,
    text: String,
}

#[derive(Clone, Default, PartialEq)]
struct Usb {
    active: String,
    /// The change waiting for a restart, on a host that supports changes.
    pending: Option<String>,
    restart: Option<&'static str>,
}

#[derive(Clone, Default, PartialEq)]
struct Warp {
    hidden: bool,
    disabled: bool,
    on: bool,
    route: &'static str,
    note: String,
}

/// A reading of the USB settings.
#[derive(Clone)]
pub enum Reading {
    Loading,
    Missing,
    Got(Rc<Value>),
}

pub struct Settings {
    app: Weak<App>,
    host: Rc<crate::host::BrowserHost>,
    dialog: HtmlDialogElement,
    pane: RwSignal<Pane>,
    path: RwSignal<Path>,
    boot: RwSignal<Option<Boot>>,
    usb: RwSignal<Usb>,
    warp: RwSignal<Warp>,
    advanced: Rc<Advanced>,
    opener: RefCell<Option<HtmlElement>>,
    reading: RefCell<Option<Rc<AbortHandle>>>,
    usb_reading: RefCell<Option<Rc<AbortHandle>>>,
    boot_timer: RefCell<Option<Timer>>,
    retry: Cell<usize>,
    epoch: RefCell<Option<String>>,
    identity: RefCell<Option<Device>>,
    confirmed: RefCell<Option<String>>,
    changing: Cell<bool>,
    held: RefCell<Option<(Mounted, Vec<Listener>, Subscription)>>,
}

fn boot_mode(mode: &str) -> Option<(&'static str, &'static str)> {
    Some(match mode {
        "l3_ready" => ("L3 已就緒", "OUT 1 包 × 1 URB，IN 回授 1 個 URB。"),
        "l3_confirming" => ("L3 確認中", "正在確認開機狀態，稍後可重開設定查看。"),
        "daily" => ("日用原版", "本次開機使用原版 USB 驅動。"),
        "daily_confirming" => ("日用確認中", "正在確認原版驅動的開機狀態。"),
        "rollback_pending" => ("待回退", "主機已排定下次開機回退。"),
        "rolling_back" => ("回退中", "主機正在回退，待重新開機後再確認。"),
        "unverified" => ("未驗證", "無法確認本次開機的音訊模式。"),
        _ => return None,
    })
}

fn joined(parts: Vec<Option<String>>) -> String {
    let text = parts.into_iter().flatten().collect::<Vec<_>>().join(" · ");
    if text.is_empty() {
        "未知".into()
    } else {
        text
    }
}

fn khz(rate: Option<u64>) -> Option<String> {
    rate.map(|rate| format!("{} kHz", rate as f64 / 1000.0))
}

/// The driver's packets per URB and depth, in words.
pub fn limit(profile: Option<&str>, cap: Option<u64>) -> String {
    let unknown = || "未知".to_owned();
    let Some(cap) = cap.filter(|cap| *cap <= 6) else { return unknown() };
    let own = cap.to_string();
    let Some(profile) = profile.filter(|profile| *profile != own) else {
        return if cap > 0 { format!("{cap} URB") } else { "驅動預設".into() };
    };
    let standard = profile.strip_prefix("std");
    let parts = standard.unwrap_or(profile).split_once('x');
    let packets = parts.filter(|(packets, depth)| {
        let number = packets.parse::<u32>().is_ok_and(|n| (1..=24).contains(&n) && n.to_string() == *packets);
        number && *depth == own
    });
    let Some((packets, _)) = packets else { return unknown() };
    let depth = if cap > 0 { format!("{cap} URB") } else { "自動深度".into() };
    let feedback = if standard.is_some() { "" } else { "（平均回授）" };
    format!("{packets} 包 × {depth}{feedback}")
}

fn preference(name: &'static str, label: &'static str) -> impl IntoView {
    let change = move |event| {
        let on = event_target_checked(&event);
        if let Some(root) = document().document_element() {
            let _ = if on { root.remove_attribute(name) } else { root.set_attribute(name, "off") };
        }
    };
    view! {
        <label class="ns-row">{label}<input type="checkbox" role="switch" checked on:change=change/></label>
    }
}

const PREFERENCES: [&str; 2] = ["data-cover-color", "data-source-quality"];

impl Settings {
    pub fn mount(app: &Rc<App>) -> Rc<Self> {
        let place: HtmlElement = find(&app.root, ".settings");
        let (pane, path) = (RwSignal::new(Pane::Settings), RwSignal::new(Path::default()));
        let (boot, usb) = (RwSignal::new(None::<Boot>), RwSignal::new(Usb::default()));
        let warp = RwSignal::new(Warp { disabled: true, ..Warp::default() });
        let shown = mount(&place, move || markup(pane, path, boot, usb, warp));
        let dialog: HtmlDialogElement = find(&place, ".ns-dialog");
        let settings = Rc::new_cyclic(|this: &Weak<Settings>| Self {
            app: Rc::downgrade(app),
            host: app.host.clone(),
            advanced: Advanced::new(app, &dialog, this.clone()),
            dialog,
            pane,
            path,
            boot,
            usb,
            warp,
            opener: RefCell::default(),
            reading: RefCell::default(),
            usb_reading: RefCell::default(),
            boot_timer: RefCell::default(),
            retry: Cell::new(0),
            epoch: RefCell::default(),
            identity: RefCell::default(),
            confirmed: RefCell::default(),
            changing: Cell::new(false),
            held: RefCell::default(),
        });
        let mut listeners = settings.listeners(&place);
        listeners.extend(launcher(&place));
        let subscription = {
            let this = Rc::downgrade(&settings);
            app.playback.subscribe(Rc::new(move |s| {
                if let Some(this) = this.upgrade() {
                    this.render(s);
                }
            }))
        };
        settings.held.replace(Some((shown, listeners, subscription)));
        settings.render(&app.playback.get());
        settings.read_usb();
        settings
    }

    fn listeners(self: &Rc<Self>, place: &HtmlElement) -> Vec<Listener> {
        let on = |target: &web_sys::EventTarget, kind, run: fn(&Rc<Self>, &web_sys::Event)| {
            let this = Rc::downgrade(self);
            listen(target, kind, move |event| {
                if let Some(this) = this.upgrade() {
                    run(&this, &event);
                }
            })
        };
        let part = |css: &str| find::<HtmlElement>(place, css);
        fn target(event: &web_sys::Event) -> Option<HtmlElement> {
            event.target().and_then(|target| target.dyn_into().ok())
        }
        fn current(event: &web_sys::Event) -> Option<HtmlElement> {
            event.current_target().and_then(|target| target.dyn_into().ok())
        }
        vec![
            on(&document(), "open-signal", |this, event| this.show(Pane::Signal, target(event))),
            on(&part(".ns-gear"), "click", |this, event| this.show(Pane::Settings, current(event))),
            on(&part(".ns-device"), "click", |this, event| this.show(Pane::Signal, current(event))),
            on(&part(".ns-path"), "click", |this, _| this.show(Pane::Signal, None)),
            on(&part(".ns-storage-open"), "click", |this, _| this.show(Pane::Storage, None)),
            on(&part(".ns-back"), "click", |this, _| this.show(Pane::Settings, None)),
            on(&part(".ns-close"), "click", |this, _| this.dialog.close()),
            on(&part(".ns-toggle-warp"), "change", |this, event| {
                // The switch shows the host's state, never the tap itself.
                let on = this.warp.with_untracked(|warp| warp.on);
                if let Some(input) = event.target().and_then(|t| t.dyn_into::<HtmlInputElement>().ok()) {
                    input.set_checked(on);
                }
                this.toggle_warp(!on);
            }),
            on(&self.dialog, "close", |this, _| this.closed()),
        ]
    }

    pub fn dispose(&self) {
        self.boot_timer.take();
        self.stop_reading();
        if let Some(reading) = self.usb_reading.take() {
            reading.abort();
        }
        self.advanced.dispose();
        self.dialog.close();
        if let Some(root) = document().document_element() {
            for name in PREFERENCES {
                let _ = root.remove_attribute(name);
            }
        }
        let held = self.held.take();
        drop(held);
    }

    pub fn is_open(&self, pane: Pane) -> bool {
        self.dialog.open() && self.pane.get_untracked() == pane
    }

    fn stop_reading(&self) {
        let reading = self.reading.take();
        if let Some(reading) = reading {
            reading.abort();
        }
    }

    // The signal path

    fn render(self: &Rc<Self>, s: &Snapshot) {
        self.advanced.update();
        let version: Option<&Version> = s.version.as_ref();
        let live = version.is_some()
            && s.phase == Phase::Playing
            && s.output.as_ref().is_some_and(|output| output.actual == "source-pages");
        let dac = s.dac.as_ref();
        let deselected = dac.is_some_and(|dac| dac.selected == Some(false));
        let available = dac.filter(|dac| live && dac.selected == Some(true)).and_then(|dac| dac.available);
        let name = dac.and_then(|dac| dac.name.clone()).filter(|_| available == Some(true));
        let status = match available {
            _ if deselected => "未選擇",
            Some(false) => "離線",
            Some(true) => "已選且可用",
            None => "待確認",
        };
        let epoch = version.map(|v| v.epoch.clone());
        if *self.epoch.borrow() != epoch {
            self.epoch.replace(epoch.clone());
            if self.is_open(Pane::Settings) {
                self.stop_reading();
                self.show_warp(None, "");
            }
        }
        // The status can leave out the selection while its proof is suspended.
        let configured = dac.and_then(|dac| dac.configured_name.clone());
        let key = (epoch, dac.and_then(|d| d.driver.clone()), dac.and_then(|d| d.device.clone()), deselected);
        let renamed = {
            let confirmed = self.confirmed.borrow();
            confirmed.is_some() && name.is_some() && *confirmed != name
        };
        // The chosen device and the proof that it plays are separate facts.
        if self.identity.borrow().as_ref() != Some(&key) || renamed {
            self.identity.replace(Some(key));
            if self.is_open(Pane::Signal) && self.usb_reading.borrow().is_some() {
                self.read_usb();
            }
            self.confirmed.take();
        }
        if available == Some(false) || deselected {
            self.confirmed.take();
        } else if let Some(known) = name.clone().or(configured.clone()) {
            self.confirmed.replace(Some(known));
        }
        let kept = self.confirmed.borrow().clone().filter(|_| s.phase != Phase::Playing);
        let known = name.or_else(|| configured.or(kept).filter(|_| available != Some(false)));
        let quality = s.source_quality.as_ref().map_or_else(
            || "未知".into(),
            |q| {
                joined(vec![
                    Some(q.codec.clone()),
                    q.bit_depth.map(|depth| format!("{depth} bit")),
                    q.bitrate_kbps.map(|rate| format!("{rate} kbps")),
                    khz(q.rate),
                ])
            },
        );
        let output = s.output.as_ref().filter(|_| s.phase == Phase::Playing).map_or_else(
            || "未知".into(),
            |o| {
                let depth = o.bit_depth.map(|depth| format!("{depth} bit"));
                joined(vec![depth, khz(o.rate), o.channels.map(|n| format!("{n} 聲道"))])
            },
        );
        let source = match s.source.as_deref() {
            Some("tidal") => "TIDAL",
            Some(other) => other,
            None => "未知",
        };
        let path = Path {
            label: known.clone().unwrap_or_else(|| status.into()),
            name: known.unwrap_or_else(|| "未知".into()),
            status,
            source: source.to_owned(),
            quality,
            output,
        };
        if self.path.with_untracked(|shown| *shown != path) {
            self.path.set(path);
        }
    }

    fn show_usb(self: &Rc<Self>, reading: &Reading) {
        let data = match reading {
            Reading::Got(data) => (**data).clone(),
            _ => Value::Null,
        };
        let supported = data["supported"] == true;
        let cap = |key: &str| safe_int(&data[key]);
        // The driver can report its limit even when changes are not possible.
        let active = limit(data["active_profile"].as_str(), cap("active_cap"));
        let restart = data["restart_required"].as_bool().filter(|_| supported);
        let unchanged = restart == Some(false)
            && cap("active_cap").is_some()
            && data["active_cap"] == data["pending_cap"]
            && data["active_profile"] == data["pending_profile"];
        let pending = if data["pending_cap"].is_null() || unchanged {
            "無".to_owned()
        } else {
            limit(data["pending_profile"].as_str(), cap("pending_cap"))
        };
        self.usb.set(Usb {
            active: match reading {
                Reading::Loading => "讀取中…".into(),
                _ if active == "未知" => "未回報".into(),
                _ => active,
            },
            pending: supported.then_some(pending),
            restart: restart.map(|restart| if restart { "是" } else { "否" }),
        });
        self.advanced.usb(reading);
    }

    fn show_boot(self: &Rc<Self>, data: Option<&Value>) {
        let field = |key: &str| data.map_or(&Value::Null, |data| &data[key]);
        // An older player says nothing of its boot mode. Never infer one from the limit.
        if field("boot_audio").is_null() && self.boot.with_untracked(Option::is_none) {
            return;
        }
        let ready =
            field("d90se_detected") == true && field("active_cap") == 1 && field("supported") == false;
        let mode = field("boot_audio").as_str().filter(|mode| boot_mode(mode).is_some());
        let mode = mode.filter(|mode| *mode != "l3_ready" || ready).unwrap_or("unverified");
        let (label, text) = boot_mode(mode).unwrap_or_default();
        let dac = match field("d90se_detected").as_bool() {
            Some(true) => "已偵測到 D90SE。\n",
            Some(false) => "未偵測到 D90SE。\n",
            None => "",
        };
        self.boot.set(Some(Boot { mode: mode.into(), label, text: format!("{dac}{text}") }));
        if let (true, Some(delay)) = (mode.ends_with("_confirming"), RETRIES.get(self.retry.get())) {
            self.retry.set(self.retry.get() + 1);
            let this = Rc::downgrade(self);
            let read = move || {
                if let Some(this) = this.upgrade() {
                    this.read_usb();
                }
            };
            self.boot_timer.replace(Some(self.host.timer(*delay, false, Rc::new(read))));
        }
    }

    /// Both panes share one read of the USB and boot state.
    fn read_usb(self: &Rc<Self>) {
        self.boot_timer.take();
        let token = Rc::new(AbortHandle::new());
        let last = self.usb_reading.replace(Some(token.clone()));
        if let Some(last) = last {
            last.abort();
        }
        if self.is_open(Pane::Signal) {
            self.show_usb(&Reading::Loading);
        }
        let (this, signal) = (self.clone(), token.signal());
        let read = self.get(USB, &signal);
        leptos::task::spawn_local(async move {
            let data = read.await;
            if signal.aborted() {
                return;
            }
            this.show_boot(data.as_ref());
            if this.is_open(Pane::Signal) {
                this.show_usb(&data.map_or(Reading::Missing, |data| Reading::Got(Rc::new(data))));
            }
        });
    }

    /// An optional service of the player. None if it is not there.
    fn get(&self, url: &str, signal: &AbortSignal) -> impl std::future::Future<Output = Option<Value>> {
        let reply = self.host.request(Request::get(url, 8000, signal.clone()));
        async move { reply.await.ok().filter(|reply| reply.ok())?.json() }
    }

    // WARP

    fn show_warp(&self, data: Option<&Value>, note: &str) {
        let data = data.filter(|data| data["ok"] == true);
        let flag = |key: &str| data.and_then(|data| data[key].as_bool());
        let manual = flag("manual") == Some(true);
        let state = flag("running").zip(flag("enabled")).zip(flag("ready")).filter(|_| manual);
        let hidden = self.app.upgrade().is_some_and(|app| app.state().logged == Some(false));
        let mut warp = Warp { hidden, disabled: true, note: note.into(), ..Warp::default() };
        match state {
            None => warp.route = if data.is_none() { "待確認" } else { "不可用" },
            Some(((running, enabled), ready)) => {
                warp.disabled = self.changing.get();
                warp.on = enabled || running;
                warp.route = match (enabled, ready) {
                    (true, true) => "已啟用",
                    (true, false) => "未就緒",
                    _ => "直連",
                };
                if note.is_empty() && enabled && !ready {
                    warp.note = "WARP 無法使用，請切回直連。".into();
                } else if note.is_empty() && running && !enabled {
                    warp.note = "服務仍在執行，可關閉以釋放記憶體。".into();
                }
            }
        }
        self.warp.set(warp);
    }

    fn read_warp(self: &Rc<Self>, note: &'static str) {
        let token = Rc::new(AbortHandle::new());
        self.reading.replace(Some(token.clone()));
        self.show_warp(None, note);
        let (this, signal) = (self.clone(), token.signal());
        let read = self.get(WARP, &signal);
        leptos::task::spawn_local(async move {
            let data = read.await;
            if !signal.aborted() {
                this.show_warp(data.as_ref(), note);
            }
        });
    }

    fn toggle_warp(self: &Rc<Self>, enabled: bool) {
        if self.changing.get() || self.warp.with_untracked(|warp| warp.hidden || warp.disabled) {
            return;
        }
        let epoch = self.epoch.borrow().clone();
        self.changing.set(true);
        self.warp.update(|warp| {
            warp.disabled = true;
            warp.note = if enabled { "正在啟動 WARP…" } else { "正在關閉 WARP…" }.into();
        });
        let request = Request::post(WARP, json!({"enabled": enabled}), 36000, AbortSignal::default());
        let (this, reply) = (self.clone(), self.host.request(request));
        leptos::task::spawn_local(async move {
            // After a lost reply the state is read again, and nothing is sent twice.
            let result = reply.await.ok().and_then(|reply| reply.json()).unwrap_or_default();
            this.changing.set(false);
            if !this.is_open(Pane::Settings) || *this.epoch.borrow() != epoch {
                return;
            }
            this.stop_reading();
            if result["ok"] == true && result["manual"] == true {
                return this.show_warp(Some(&result), "");
            }
            this.read_warp(if result["error"] == "warp_busy" {
                "下載或連線使用中，請稍後再試。"
            } else {
                "切換未確認，請確認服務狀態後再試。"
            });
        });
    }

    // The dialog

    pub fn show(self: &Rc<Self>, pane: Pane, origin: Option<HtmlElement>) {
        let Some(app) = self.app.upgrade() else { return };
        self.stop_reading();
        self.advanced.reset();
        self.pane.set(pane);
        self.render(&app.playback.get());
        if !self.dialog.open() {
            self.opener.replace(origin);
            let _ = self.dialog.show_modal();
        }
        self.dialog.set_scroll_top(0);
        focus(&find::<HtmlElement>(&self.dialog, ".ns-close"));
        match pane {
            Pane::Storage => self.advanced.storage(),
            Pane::Signal => self.read_usb(),
            Pane::Settings => {
                self.read_usb();
                if app.state().logged == Some(false) {
                    self.advanced.update();
                    self.show_warp(None, "");
                } else {
                    self.advanced.account();
                    self.read_warp("");
                }
            }
        }
    }

    /// The account just signed in here. Its settings can now be read.
    pub fn signed_in(self: &Rc<Self>) {
        self.advanced.update();
        if self.app.upgrade().is_some_and(|app| app.state().logged_in()) {
            self.read_warp("");
        }
    }

    fn closed(&self) {
        if self.dialog.open() {
            return;
        }
        self.advanced.reset();
        self.stop_reading();
        let opener = self.opener.borrow().clone();
        if let Some(opener) = &opener {
            focus(opener);
        }
        // The appearance switch may have hidden the button that opened this.
        if !opener.is_some_and(|opener| is_active(&opener)) {
            if let Some(app) = self.app.upgrade() {
                focus(&find::<HtmlElement>(&app.root, ".ns-gear"));
            }
        }
    }
}

fn markup(
    pane: RwSignal<Pane>,
    path: RwSignal<Path>,
    boot: RwSignal<Option<Boot>>,
    usb: RwSignal<Usb>,
    warp: RwSignal<Warp>,
) -> impl IntoView {
    let label = move || path.with(|p| p.label.clone());
    // A healthy L3 path belongs in Settings. Keep warnings next to the DAC.
    let badge = move || boot.with(|b| b.as_ref().is_some_and(|b| b.mode != "l3_ready"));
    let info = move || {
        view! {
            <div class="ns-boot-info" aria-live="polite" hidden=move || boot.with(Option::is_none)>
                <dl><div><dt>"本次開機"</dt>
                    <dd>{move || boot.with(|b| b.as_ref().map(|b| b.label).unwrap_or_default())}</dd></div></dl>
                <p>{move || boot.with(|b| b.as_ref().map(|b| b.text.clone()).unwrap_or_default())}</p>
            </div>
        }
    };
    let row = |name: &'static str, class: &'static str, read: fn(&Path) -> String| {
        view! { <div><dt>{name}</dt><dd class=class>{move || path.with(read)}</dd></div> }
    };
    view! {
        <div class="ns-dock">
            <button type="button" class="ns-device" aria-haspopup="dialog"
                aria-label=move || format!("訊號路徑，{}", label())
                aria-describedby=move || badge().then_some("ns-boot")>
                <svg aria-hidden="true" viewBox="0 0 24 24"><rect x="2" y="5" width="20" height="14" rx="3"/>
                    <path d="M6 12h3"/><circle cx="16" cy="12" r="3"/></svg><span>{label}</span>
                <small class="ns-boot" id="ns-boot" hidden=move || !badge()
                    data-mode=move || boot.with(|b| b.as_ref().map(|b| b.mode.clone()))>
                    {move || boot.with(|b| b.as_ref().map(|b| b.label).unwrap_or_default())}</small>
            </button>
            <button type="button" class="ns-gear" aria-label="設定" aria-haspopup="dialog">
                <svg aria-hidden="true" viewBox="0 0 24 24"><circle cx="12" cy="12" r="3.5"/>
                    <path d="M9.5 2h5l.7 2.7 2 1.2 2.7-.7 2.5 4.3-2 2v1l2 2-2.5 4.3-2.7-.7-2 1.2-.7 2.7h-5l-.7-2.7-2-1.2-2.7.7-2.5-4.3 2-2v-1l-2-2 2.5-4.3 2.7.7 2-1.2Z"/></svg>
                <span>"設定"</span>
            </button>
        </div>
        <dialog class="ns-dialog" aria-labelledby="ns-heading">
            <div class="ns-head"><h2 id="ns-heading">{move || match pane.get() {
                    Pane::Storage => "進階音訊儲存",
                    Pane::Signal => "訊號路徑",
                    Pane::Settings => "設定",
                }}</h2>
                <button type="button" class="ns-close" aria-label="關閉" autofocus>"×"</button>
            </div>
            <section class="ns-settings" hidden=move || pane.get() != Pane::Settings>
                <h3>"音訊輸出"</h3>
                {info()}
                <button type="button" class="ns-row ns-path">"訊號路徑與 URB"<span>{label}</span></button>
                <h3>"系統"</h3>
                <button type="button" class="ns-row ns-storage-open">"進階音訊儲存"</button>
                <h3>"外觀"</h3>
                {preference(PREFERENCES[0], "背景跟隨封面色")}
                {preference(PREFERENCES[1], "顯示音源規格")}
                <p>"外觀設定只適用於此分頁，重新整理後重設。"</p>
                <h3>"TIDAL"</h3>
                <div class="ns-login ns-catalog"></div>
                <div class="ns-library" hidden></div>
                <label class="ns-row ns-warp-row" hidden=move || warp.with(|w| w.hidden)>"WARP"
                    <span class="ns-route">{move || warp.with(|w| w.route)}</span>
                    <input type="checkbox" role="switch" aria-label="啟用 WARP" class="ns-toggle-warp"
                        aria-describedby="ns-warp-note" disabled=move || warp.with(|w| w.disabled)
                        prop:checked=move || warp.with(|w| w.on)/></label>
                <p class="ns-warp-note" id="ns-warp-note" role="status">{move || warp.with(|w| w.note.clone())}</p>
                <div class="ns-home">
                    <h3>"主畫面"</h3>
                    <a class="ns-row ns-install" target="_blank" rel="noopener noreferrer"
                        referrerpolicy="no-referrer" hidden>"安裝 Extreme"
                        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 18 18 6M7 6h11v11"/></svg>
                    </a>
                    <p>"iPhone 請在 Safari 點「分享」，再選「加入主畫面」。"<br/>
                        "Android 請在 Chrome 選單選「加到主畫面」。使用區網 HTTP 網址時，可能只會建立捷徑。"</p>
                </div>
                <div class="ns-connection" hidden>
                    <h3>"目前連線"</h3>
                    <div class="ns-row"><span></span><button type="button">"更換播放器"</button></div>
                </div>
            </section>
            <section class="ns-signal" hidden=move || pane.get() != Pane::Signal>
                <dl>
                    {row("來源", "ns-source", |p| p.source.clone())}
                    {row("實得格式", "ns-quality", |p| p.quality.clone())}
                    {row("輸出格式", "ns-output", |p| p.output.clone())}
                    {row("DAC", "ns-name", |p| p.name.clone())}
                    <div><dt>"輸出狀態"</dt>
                        <dd class="ns-status" role="status">{move || path.with(|p| p.status)}</dd></div>
                </dl>
                <h3>"USB 傳輸設定"</h3>
                {info()}
                <div class="ns-geometry"><dl><div><dt>"播放模式"</dt><dd class="ns-mode"></dd></div></dl></div>
                <dl aria-live="polite">
                    <div><dt>"USB 生效上限"</dt><dd class="ns-active">{move || usb.with(|u| u.active.clone())}</dd></div>
                    <div hidden=move || usb.with(|u| u.pending.is_none())><dt>"待套用"</dt>
                        <dd class="ns-pending">{move || usb.with(|u| u.pending.clone())}</dd></div>
                    <div hidden=move || usb.with(|u| u.restart.is_none())><dt>"需重啟"</dt>
                        <dd class="ns-restart">{move || usb.with(|u| u.restart)}</dd></div>
                </dl>
                <div class="ns-urb-editor"></div>
                <button type="button" class="ns-row ns-back" aria-label="設定">"設定"</button>
            </section>
            <section class="ns-storage" hidden=move || pane.get() != Pane::Storage></section>
        </dialog>
    }
}

/// Offer the installer, or if the installed launcher shows this page, its way back.
fn launcher(place: &HtmlElement) -> Vec<Listener> {
    let home: HtmlElement = find(place, ".ns-home");
    let parent = window().parent().ok().flatten().filter(|parent| *parent != window());
    let Some(parent) = parent else {
        let guide: HtmlElement = find(&home, "p");
        let navigator = window().navigator();
        let agent = navigator.user_agent().unwrap_or_default();
        let tablet = navigator.platform().is_ok_and(|p| p == "MacIntel") && navigator.max_touch_points() > 1;
        if ["iPhone", "iPad", "iPod"].iter().any(|device| agent.contains(device)) || tablet {
            guide.set_text_content(Some("在 Safari 開啟此頁，點「分享」，再選「加入主畫面」。"));
        } else if window().location().protocol().is_ok_and(|protocol| protocol == "http:") {
            let install: HtmlElement = find(&home, ".ns-install");
            let location = window().location();
            let (host, port) = (location.hostname().unwrap_or_default(), location.port().unwrap_or_default());
            let _ = install.set_attribute("href", &install_url(LAUNCHER, &host, &port));
            install.set_hidden(false);
            guide.set_text_content(Some("請用 Chrome 開啟安裝頁，依提示配對播放器。"));
        }
        return Vec::new();
    };
    let connection: HtmlElement = find(place, ".ns-connection");
    let change: HtmlElement = find(&connection, "button");
    let verified = Rc::new(Cell::new(false));
    let listening = {
        let (parent, verified, connection) = (parent.clone(), verified.clone(), connection.clone());
        listen(&window(), "message", move |event| {
            let Some(event) = event.dyn_ref::<MessageEvent>().filter(|_| !verified.get()) else { return };
            let from_parent = event.source().is_some_and(|source| js_sys::Object::is(&source, &parent));
            if !from_parent
                || event.origin() != origin(LAUNCHER)
                || event.data().as_string().as_deref() != Some("extreme:launcher")
            {
                return;
            }
            verified.set(true);
            home.set_hidden(true);
            let host = window().location().host().unwrap_or_default();
            find::<HtmlElement>(&connection, "span").set_text_content(Some(&host));
            connection.set_hidden(false);
        })
    };
    let leaving = {
        let parent = parent.clone();
        listen(&change, "click", move |_| {
            if verified.get() {
                let _ = parent.post_message(&"extreme:change-player".into(), origin(LAUNCHER));
            }
        })
    };
    let _ = parent.post_message(&"extreme:ready".into(), origin(LAUNCHER));
    vec![listening, leaving]
}
