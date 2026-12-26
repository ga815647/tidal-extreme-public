//! Signing in and out, the storage limits and the USB profile.
//!
//! Nothing polls except an explicit device link, and no uncertain save is repeated.

use crate::app::App;
use crate::dom::{find, listen, mount, Listener, Mounted, Slot};
use crate::host::BrowserHost;
use crate::settings::{limit, Pane, Reading, Settings};
use futures::future::{FutureExt, LocalBoxFuture};
use leptos::html::{Input, Select};
use leptos::prelude::*;
use remote_core::catalog::Shelves;
use remote_core::contract::{Phase, Snapshot};
use remote_core::io::{AbortHandle, AbortSignal, Host, Request, Timer};
use remote_core::json::{safe_int, truthy};
use remote_core::language::tr;
use remote_core::tr_format;
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::rc::{Rc, Weak};
use web_sys::{HtmlButtonElement, HtmlDialogElement, HtmlElement};

const GIB: f64 = 1_073_741_824.0;
const STORAGE: &str = "/api/settings/tidal-storage";
const LINK: &str = "/api/settings/tidal-login/";
const USB: &str = "/api/system/usb-urb";
fn cleanup_label() -> &'static str {
    tr(
        "主機未能清除上次的登入資料。按「登入」會先重試清除。",
        "The host could not clear the previous sign-in. Select Sign in to try clearing it again.",
    )
}

#[cfg(feature = "collection")]
pub type Binding = futures::future::Shared<LocalBoxFuture<'static, Result<Rc<Value>, String>>>;

/// The account shown, as the player itself identified it.
#[derive(Clone, Debug, PartialEq)]
pub struct Identity {
    pub account: String,
    pub owner: String,
    pub epoch: Option<String>,
    pub display: String,
}

/// The binding of a signed-out player, read once for this pane.
#[derive(Clone)]
struct Bound {
    scope: AbortSignal,
    #[cfg(feature = "collection")]
    read: Binding,
    /// Account and owner, once verified as a pair that can be released.
    pair: Rc<RefCell<Option<(String, String)>>>,
}

#[derive(Clone, Default, PartialEq)]
struct Login {
    name: String,
    can_sign_in: bool,
    /// A device link is starting or running.
    linking: bool,
    known: bool,
    locked: bool,
    retained: bool,
    code: Option<String>,
    note: String,
    sync: &'static str,
}

pub struct Advanced {
    app: Weak<App>,
    host: Rc<BrowserHost>,
    settings: Weak<Settings>,
    dialog: HtmlDialogElement,
    login: RwSignal<Login>,
    life: RefCell<Rc<AbortHandle>>,
    timer: RefCell<Option<Timer>>,
    attempt: RefCell<Option<String>>,
    identity: RefCell<Option<Identity>>,
    requested: RefCell<Option<String>>,
    binding: RefCell<Option<Bound>>,
    signing_out: Cell<bool>,
    saving: Rc<Cell<bool>>,
    editor: Slot,
    pane: Slot,
    #[cfg(feature = "collection")]
    panel: Rc<crate::library_panel::Panel>,
    held: RefCell<Option<(Mounted, Vec<Listener>)>>,
}

fn hex(id: &str) -> bool {
    id.len() == 32 && id.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'))
}

fn gib(bytes: &Value) -> String {
    safe_int(bytes).map_or_else(
        || tr("未知", "Unknown").into(),
        |bytes| format!("{} GiB", (bytes as f64 / GIB * 1000.0).round() / 1000.0),
    )
}

fn confirm(question: &str) -> bool {
    window().confirm_with_message(question).unwrap_or(false)
}

impl Advanced {
    pub fn new(app: &Rc<App>, dialog: &HtmlDialogElement, settings: Weak<Settings>) -> Rc<Self> {
        let login = RwSignal::new(Login::default());
        let place: HtmlElement = find(dialog, ".ns-login");
        let shown = mount(&place, move || login_view(login));
        let advanced = Rc::new(Self {
            app: Rc::downgrade(app),
            host: app.host.clone(),
            settings,
            dialog: dialog.clone(),
            login,
            life: RefCell::default(),
            timer: RefCell::default(),
            attempt: RefCell::default(),
            identity: RefCell::default(),
            requested: RefCell::default(),
            binding: RefCell::default(),
            signing_out: Cell::new(false),
            saving: Rc::default(),
            editor: Slot::new(find(dialog, ".ns-urb-editor")),
            pane: Slot::new(find(dialog, ".ns-storage")),
            #[cfg(feature = "collection")]
            panel: crate::library_panel::Panel::new(app, dialog),
            held: RefCell::default(),
        });
        let on = |css: &str, run: fn(&Rc<Self>)| {
            let this = Rc::downgrade(&advanced);
            listen(&find::<HtmlElement>(&place, css), "click", move |_| {
                if let Some(this) = this.upgrade() {
                    run(&this);
                }
            })
        };
        let listeners = vec![
            on(".ns-signin", Self::sign_in),
            on(".ns-signout", |this| {
                let identity = this.identity.borrow().clone();
                let state = this.state();
                if let Some(identity) =
                    identity.filter(|i| state.logged_in() && state.account.as_ref() == Some(&i.account))
                {
                    if !this.login.with_untracked(|login| login.locked) {
                        this.sign_out(identity.account, identity.owner);
                    }
                }
            }),
            on(".ns-release", |this| {
                let bound = this.binding.borrow().clone().filter(|bound| !bound.scope.aborted());
                let pair = bound.and_then(|bound| bound.pair.borrow().clone());
                let idle = this.login.with_untracked(|login| !login.linking);
                if let Some((account, owner)) = pair.filter(|_| idle && this.state().logged == Some(false)) {
                    this.sign_out(account, owner);
                }
            }),
            on(".ns-cancel-login", |this| this.open(Pane::Settings)),
        ];
        advanced.held.replace(Some((shown, listeners)));
        advanced
    }

    fn state(&self) -> remote_core::library::HostState {
        self.app.upgrade().map(|app| app.state()).unwrap_or_default()
    }

    fn open(&self, pane: Pane) {
        if let Some(settings) = self.settings.upgrade() {
            settings.show(pane, None);
        }
    }

    fn signal(&self) -> AbortSignal {
        self.life.borrow().signal()
    }

    fn live(&self, token: &AbortSignal) -> bool {
        !token.aborted() && self.dialog.open()
    }

    fn settings_open(&self) -> bool {
        self.settings.upgrade().is_some_and(|settings| settings.is_open(Pane::Settings))
    }

    fn refresh(&self) -> LocalBoxFuture<'static, bool> {
        let read = self.app.upgrade().map(|app| app.playback.refresh());
        read.unwrap_or_else(|| futures::future::ready(false).boxed_local())
    }

    /// Send at once. An error is the host's own code, or "unknown".
    fn send(
        &self,
        path: &str,
        token: AbortSignal,
        body: Option<Value>,
    ) -> LocalBoxFuture<'static, Result<Value, String>> {
        let request = match body {
            Some(body) => Request::post(path, body, 24000, token),
            None => Request::get(path, 24000, token),
        };
        let reply = self.host.request(request);
        async move {
            let unknown = || "unknown".to_owned();
            let reply = reply.await.map_err(|_| unknown())?;
            let body = reply.json().ok_or_else(unknown)?;
            if !reply.ok() || !truthy(&body) || body["ok"] == false || truthy(&body["error"]) {
                return Err(body["error"].as_str().map_or_else(unknown, str::to_owned));
            }
            Ok(body)
        }
        .boxed_local()
    }

    /// Leave whatever the last pane was doing. A device link is given up on the host.
    pub fn reset(&self) {
        self.timer.take();
        let last = self.life.replace(Rc::new(AbortHandle::new()));
        last.abort();
        self.saving.set(false);
        self.identity.take();
        self.requested.take();
        self.binding.take();
        #[cfg(feature = "collection")]
        self.panel.reset();
        let attempt = self.attempt.take();
        if let Some(attempt) = attempt {
            let cancel = self.send(
                &format!("{LINK}cancel"),
                AbortSignal::default(),
                Some(json!({"attempt": attempt})),
            );
            self.host.spawn(cancel.map(drop).boxed_local());
        }
        self.login.update(|login| {
            *login = Login { sync: login.sync, can_sign_in: login.can_sign_in, ..Login::default() };
        });
    }

    pub fn dispose(&self) {
        self.reset();
        self.editor.clear();
        self.pane.clear();
        let held = self.held.take();
        drop(held);
    }

    // Signing in

    fn link_failed(&self, code: &str) {
        self.attempt.take();
        self.login.update(|login| {
            login.linking = false;
            login.code = None;
            login.note = match code {
                "logout_failed" => cleanup_label(),
                "different_account" => {
                    tr("請使用原來的 TIDAL 帳號和地區。", "Use the original TIDAL account and region.")
                }
                "link_pending" => {
                    tr("已有連結進行中，請稍後再試。", "Linking is already in progress. Try again later.")
                }
                "link_expired" => tr("裝置代碼已過期，請重新登入。", "Device code expired. Sign in again."),
                "already_connected" => tr("已連結，請重新整理確認。", "Linked. Refresh to confirm."),
                _ => tr("未能確認登入，請稍後再試。", "Could not confirm sign-in. Try again later."),
            }
            .into();
        });
    }

    fn sign_in(self: &Rc<Self>) {
        let state = self.state();
        let busy = self.login.with_untracked(|login| login.linking) || self.signing_out.get();
        if !state.enabled || state.logged_in() || busy {
            return;
        }
        let token = self.signal();
        self.login.update(|login| {
            login.linking = true;
            login.note = tr("正在取得裝置代碼…", "Getting device code…").into();
        });
        let start = self.send(&format!("{LINK}start"), token.clone(), Some(json!({})));
        let this = self.clone();
        leptos::task::spawn_local(async move {
            let started = start.await;
            if !this.live(&token) {
                return;
            }
            let data = match started {
                Ok(data) => data,
                Err(code) => return this.link_failed(&code),
            };
            let plain = |code: &&str| {
                (4..=16).contains(&code.len()) && code.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-')
            };
            let attempt = data["attempt"].as_str().filter(|attempt| !attempt.is_empty());
            let (Some(attempt), Some(code)) = (attempt, data["code"].as_str().filter(plain)) else {
                return this.link_failed("");
            };
            this.attempt.replace(Some(attempt.to_owned()));
            this.login.update(|login| {
                login.code = Some(code.to_owned());
                login.note = tr("等候 TIDAL 確認…", "Waiting for TIDAL…").into();
            });
            this.poll(token);
        });
    }

    fn poll(self: &Rc<Self>, token: AbortSignal) {
        let this = Rc::downgrade(self);
        let ask = move || {
            let Some(this) = this.upgrade() else { return };
            let Some(attempt) = this.attempt.borrow().clone().filter(|_| this.live(&token)) else { return };
            let poll = this.send(&format!("{LINK}poll"), token.clone(), Some(json!({"attempt": attempt})));
            let token = token.clone();
            leptos::task::spawn_local(async move {
                let data = poll.await;
                if !this.live(&token) {
                    return;
                }
                match data {
                    Ok(data) if data["pending"] == true => this.poll(token),
                    Ok(data) if data["logged_in"] == true => {
                        this.attempt.take();
                        this.login.update(|login| {
                            login.linking = false;
                            login.code = None;
                            login.note = String::new();
                        });
                        this.refresh().await;
                        // The new status may already have started the account's own read.
                        if let Some(settings) = this.settings.upgrade().filter(|_| this.live(&token)) {
                            settings.signed_in();
                        }
                    }
                    Ok(_) => this.link_failed(""),
                    Err(code) => this.link_failed(&code),
                }
            });
        };
        self.timer.replace(Some(self.host.timer(3000, false, Rc::new(ask))));
    }

    /// A revoked login is not in the playback status. Read what the player is bound to.
    fn load_binding(self: &Rc<Self>, app: &App) {
        let read = app.library.inspect().shared();
        let bound = Bound {
            scope: app.library.scope(),
            #[cfg(feature = "collection")]
            read: read.clone(),
            pair: Rc::default(),
        };
        self.binding.replace(Some(bound.clone()));
        let this = self.clone();
        leptos::task::spawn_local(async move {
            // Without a verified pair, releasing is never offered.
            let Ok(state) = read.await else { return };
            let current =
                this.binding.borrow().as_ref().is_some_and(|now| Rc::ptr_eq(&now.pair, &bound.pair));
            let id = |key: &str| state[key].as_str().filter(|id| hex(id)).map(str::to_owned);
            let retained = state["status"] == "reauth_required" && !this.state().logged_in();
            let (Some(account), Some(owner)) = (id("account"), id("owner")) else { return };
            if current && retained && !bound.scope.aborted() {
                bound.pair.replace(Some((account, owner)));
                this.login.update(|login| login.retained = true);
            }
        });
    }

    pub fn update(self: &Rc<Self>) {
        let Some(app) = self.app.upgrade() else { return };
        let state = self.state();
        let sync = match state.account_sync.as_deref() {
            Some("failed") if state.logged_in() => tr(
                "登入資料未能儲存，重開機後可能需要重新登入。",
                "Could not save sign-in. You may need to sign in again after rebooting.",
            ),
            Some("failed") => tr(
                "無法確認主機已清除登入資料，重開機後可能恢復原帳號。",
                "Could not confirm sign-out on the host. The previous account may return after a reboot.",
            ),
            Some("pending") => tr("正在儲存帳號狀態…", "Saving account status…"),
            _ => "",
        };
        let (linking, warned) =
            self.login.with_untracked(|login| (login.linking, login.note == cleanup_label()));
        let mut note = None;
        if !state.logged_in() && state.logout_failed && !linking && self.attempt.borrow().is_none() {
            note = Some(cleanup_label());
        } else if (state.logged_in() || !state.logout_failed) && warned {
            note = Some("");
        }
        let signed_in = state.logged_in() && state.enabled;
        let same = self.identity.borrow().as_ref().is_some_and(|identity| {
            signed_in && state.account.as_ref() == Some(&identity.account) && state.epoch == identity.epoch
        });
        if !same {
            self.identity.take();
        }
        let open = self.settings_open();
        if !signed_in {
            self.requested.take();
        } else if open {
            self.account();
        }
        let ended = self.binding.borrow().as_ref().is_some_and(|bound| {
            bound.scope.aborted() || state.logged != Some(false) || !app.library.enabled()
        });
        if ended {
            self.binding.take();
        }
        if open && state.logged == Some(false) && app.library.enabled() && self.binding.borrow().is_none() {
            self.load_binding(&app);
        }
        #[cfg(feature = "collection")]
        if open {
            let read = self.binding.borrow().as_ref().map(|bound| bound.read.clone());
            self.panel.update(self.identity.borrow().clone(), read);
        }
        let identity = self.identity.borrow().clone();
        let name = identity.as_ref().map(|identity| identity.display.clone()).filter(|name| !name.is_empty());
        let bound = self.binding.borrow().as_ref().is_some_and(|bound| bound.pair.borrow().is_some());
        let mut next = self.login.get_untracked();
        next.name = name.unwrap_or_else(|| {
            match state.logged {
                Some(true) => tr("已登入", "Signed in"),
                Some(false) => tr("未登入", "Signed out"),
                None => tr("待確認", "Pending"),
            }
            .into()
        });
        next.can_sign_in = state.enabled && state.logged == Some(false);
        next.known = identity.is_some();
        next.locked = self.signing_out.get() || state.account_sync.as_deref() == Some("pending");
        next.retained = bound;
        next.sync = sync;
        if let Some(note) = note {
            next.note = note.into();
        }
        if self.login.with_untracked(|login| *login != next) {
            self.login.set(next);
        }
        find::<HtmlButtonElement>(&self.dialog, ".ns-storage-open").set_disabled(state.logged == Some(false));
        let direct = app.playback.get().output.is_some_and(|output| output.actual == "source-pages");
        let mode: HtmlElement = find(&self.dialog, ".ns-mode");
        mode.set_text_content(Some(if direct {
            tr("Source Pages 直送", "Source Pages direct")
        } else {
            tr("待確認", "Pending")
        }));
    }

    /// Read whose account this is, once per login and pane.
    pub fn account(self: &Rc<Self>) {
        let (token, state) = (self.signal(), self.state());
        let Some(account) = state.account.clone().filter(|_| state.enabled && state.logged_in()) else {
            return;
        };
        let key = format!("{account}-{}", state.epoch.clone().unwrap_or_default());
        if self.requested.borrow().as_ref() == Some(&key) {
            return;
        }
        self.requested.replace(Some(key));
        let read = self.send(&format!("{LINK}account"), token.clone(), None);
        let this = self.clone();
        leptos::task::spawn_local(async move {
            // If the details are not there, the last verified login stays as shown.
            let Ok(data) = read.await else { return };
            let now = this.state();
            let owner = data["owner"].as_str().filter(|owner| hex(owner));
            let same = now.logged_in()
                && now.account.as_ref() == Some(&account)
                && data["account"] == account.as_str()
                && now.epoch == state.epoch;
            let Some(owner) = owner.filter(|_| same && this.live(&token)) else { return };
            this.identity.replace(Some(Identity {
                account,
                owner: owner.to_owned(),
                epoch: state.epoch,
                display: data["display"].as_str().unwrap_or_default().to_owned(),
            }));
            this.update();
        });
    }

    fn sign_out(self: &Rc<Self>, account: String, owner: String) {
        let Some(app) = self.app.upgrade() else { return };
        let question = tr(
            "要登出這台 NUC 的 TIDAL 嗎？播放會停止，當前曲列會關閉。",
            "Sign out of TIDAL on this NUC? Playback will stop and the current queue will close.",
        );
        if self.signing_out.get() || !confirm(question) {
            return;
        }
        let (token, scope) = (self.signal(), app.library.scope());
        let signed_out = !self.state().logged_in();
        self.signing_out.set(true);
        self.login.update(|login| login.locked = true);
        let request = self.send(
            &format!("{LINK}logout"),
            token.clone(),
            Some(json!({"account": account, "owner": owner})),
        );
        let this = self.clone();
        leptos::task::spawn_local(async move {
            let result =
                request.await.and_then(|r| if r["logged_in"] == false { Ok(()) } else { Err(String::new()) });
            let same_scope = |app: &App| scope.same(&app.library.scope());
            this.signing_out.set(false);
            if result.is_ok() && !same_scope(&app) && this.state().logged_in() {
                // Someone else signed in meanwhile. Their login is not this one's.
                return this.update();
            }
            match &result {
                Ok(()) => {
                    if app.library.enabled() {
                        app.library.released(&scope);
                    }
                    if this.live(&token) {
                        this.identity.take();
                    }
                }
                Err(code) if this.live(&token) => {
                    let warp = code == "disable_warp";
                    this.login.update(|login| {
                        login.note = if warp {
                            tr("請先關閉 WARP，再登出。", "Turn off WARP before signing out.")
                        } else {
                            tr(
                                "無法確認登出結果，請重新開啟設定。",
                                "Could not confirm sign-out. Reopen Settings.",
                            )
                        }
                        .into();
                        login.locked = !warp;
                    });
                }
                Err(_) => {}
            }
            if this.dialog.open() && (!this.live(&token) || !same_scope(&app)) {
                this.update();
            }
            this.refresh().await;
            if !this.live(&token) || this.state().logged != Some(false) {
                return;
            }
            if result.is_ok() && signed_out {
                return this.update();
            }
            let warning = this.login.with_untracked(|login| login.note.clone());
            this.open(Pane::Settings);
            if result.is_err() && !this.state().logout_failed {
                this.login.update(|login| login.note = warning);
            }
        });
    }

    // The USB profile

    pub fn usb(self: &Rc<Self>, reading: &Reading) {
        let Reading::Got(data) = reading else { return self.editor.clear() };
        let state = self.state();
        let allowed: Vec<String> = data["allowed_profiles"]
            .as_array()
            .into_iter()
            .flatten()
            .filter_map(|p| Some(p.as_str()?.to_owned()))
            .collect();
        let pending = data["pending_profile"].as_str().unwrap_or_default().to_owned();
        let editable = state.enabled
            && state.logged_in()
            && data["supported"] == true
            && data["profile_version"] == 2
            && !truthy(&data["restart_pending"])
            && allowed.contains(&pending);
        if !editable {
            let restarting = truthy(&data["restart_pending"]);
            let note = if restarting {
                tr("主機正等候重啟。", "Reboot pending.")
            } else {
                tr("此主機暫時只能查看 URB 上限。", "This host only reports the URB limit.")
            };
            return self.editor.show(move || view! { <p role="status">{note}</p> });
        }
        let known: Vec<String> = allowed.into_iter().filter(|profile| known_profile(profile)).collect();
        let this = self.clone();
        self.editor.show(move || this.usb_editor(known, pending));
    }

    fn usb_editor(self: &Rc<Self>, known: Vec<String>, pending: String) -> impl IntoView {
        let (group, depth) = (RwSignal::new(split(&pending).0), RwSignal::new(pending.clone()));
        let (saving, note) = (
            RwSignal::new(false),
            RwSignal::new(String::from(tr(
                "儲存後須重開 NUC 才生效。重開會退出本次 RAM Preview，回到磁碟版。",
                "Reboot the NUC to apply. This will exit RAM Preview and return to the disk version.",
            ))),
        );
        let mut groups: Vec<String> = Vec::new();
        for profile in &known {
            let (group, _) = split(profile);
            if !groups.contains(&group) {
                groups.push(group);
            }
        }
        let options = {
            let known = known.clone();
            move |group: &str| known.iter().filter(|p| split(p).0 == group).cloned().collect::<Vec<_>>()
        };
        let choose = {
            let options = options.clone();
            move |event| {
                let next = event_target_value(&event);
                let same = split(&depth.get_untracked()).1;
                let found = options(&next);
                let kept = found.iter().find(|profile| split(profile).1 == same).or(found.first());
                depth.set(kept.cloned().unwrap_or_default());
                group.set(next);
            }
        };
        let shown = options.clone();
        let many = move || shown(&group.get()).len() > 1;
        let depths = move |group: String| {
            let rows = options(&group).into_iter().map(|profile| {
                let cap = split(&profile).1;
                let name = if cap == "0" { tr("預設", "Default").into() } else { format!("{cap} URB") };
                let chosen = depth.with_untracked(|depth| *depth == profile);
                view! { <option value=profile selected=chosen>{name}</option> }
            });
            rows.collect_view()
        };
        let packets = groups.into_iter().map(|value| {
            let name = match value.as_str() {
                "default" => tr("驅動預設", "Driver defaults").into(),
                "auto" => tr("自動", "Automatic").into(),
                group => match group.strip_prefix("std") {
                    Some(packets) => tr_format!("{packets} 包", "{packets} packets"),
                    None => limit(Some(group), group.split_once('x').and_then(|(_, cap)| cap.parse().ok())),
                },
            };
            let chosen = group.get_untracked() == value;
            view! { <option value=value selected=chosen>{name}</option> }
        });
        let packets = packets.collect_view();
        let original = pending.clone();
        let unchanged = move || saving.get() || depth.with(|depth| depth.is_empty() || *depth == original);
        let (this, busy) = (self.clone(), self.saving.clone());
        let save = move |_| {
            let profile = depth.get_untracked();
            if busy.replace(true) || profile.is_empty() || profile == pending {
                return;
            }
            let token = this.signal();
            saving.set(true);
            note.set(tr("正在儲存…", "Saving…").into());
            let body = json!({"profile": profile, "expected_pending_profile": pending});
            let (this, busy, reply) = (this.clone(), busy.clone(), this.send(USB, token.clone(), Some(body)));
            leptos::task::spawn_local(async move {
                let result = reply.await;
                if !this.live(&token) {
                    return;
                }
                busy.set(false);
                match result {
                    Ok(data) if data["pending_profile"] == profile.as_str() => this.open(Pane::Signal),
                    Err(code) if code == "conflict" => note.set(
                        tr(
                            "其他裝置已變更設定，請重開此頁確認。",
                            "Another device changed the settings. Reopen this page to check them.",
                        )
                        .into(),
                    ),
                    _ => note.set(
                        tr(
                            "儲存未確認，請重開此頁檢查下次設定。",
                            "Save unconfirmed. Reopen this page to check the next boot settings.",
                        )
                        .into(),
                    ),
                }
            });
        };
        view! {
            <label class="ns-field">{tr("每個 URB 的封包數", "Packets per URB")}
                <select class="ns-packets" disabled=move || saving.get() on:change=choose>{packets}</select></label>
            <label class="ns-field" hidden=move || !many()>{tr("URB 深度", "URB depth")}
                <select class="ns-depth" disabled=move || saving.get()
                    on:change=move |event| depth.set(event_target_value(&event))>{crate::dom::options(group, depths)}</select></label>
            <button type="button" class="ns-action" disabled=unchanged on:click=save>{tr("儲存下次開機設定", "Save for next boot")}</button>
            <p role="status">{move || note.get()}</p>
        }
    }

    // The storage limits

    pub fn storage(self: &Rc<Self>) {
        let this = self.clone();
        // The form's signals live and end with its view.
        self.pane.show(move || {
            let form = Rc::new(StorageForm::new(&this));
            let view = form.view();
            form.load();
            view
        });
    }
}

fn login_view(login: RwSignal<Login>) -> impl IntoView {
    let read = move |field: fn(&Login) -> bool| move || login.with(field);
    let name = move || login.with(|l| l.name.clone());
    view! {
        <div class="ns-row"><span class="ns-auth" title=name>{name}</span>
            <button type="button" class="ns-signin" hidden=read(|l| !l.can_sign_in) disabled=read(|l| l.linking)>{tr("登入", "Sign in")}</button>
            <button type="button" class="ns-signout" hidden=read(|l| !l.known) disabled=read(|l| l.locked)>{tr("登出", "Sign out")}</button></div>
        <div class="ns-retained" hidden=read(|l| !l.retained)>
            <p>{tr("原綁定已保留。請用原帳號重新登入，或解除綁定後換帳。", "Your account is still linked. Sign back in with that account or unlink it to switch accounts.")}</p>
            <button type="button" class="ns-release ns-action" disabled=read(|l| l.linking || l.locked)>
                {tr("解除原帳號綁定", "Unlink previous account")}</button></div>
        <div class="ns-challenge" hidden=read(|l| l.code.is_none())>
            <p>{tr("在 TIDAL 裝置連結頁輸入此代碼，完成後回到這裡。", "Enter this code on the TIDAL device page, then return here.")}</p>
            <strong class="ns-code">{move || login.with(|l| l.code.clone())}</strong>
            <a href="https://link.tidal.com/" target="_blank" rel="noopener noreferrer"
                referrerpolicy="no-referrer">{tr("開啟 TIDAL", "Open TIDAL")}</a>
            <button type="button" class="ns-cancel-login">{tr("取消連結", "Cancel linking")}</button></div>
        <p role="status" class="ns-account-note">{move || login.with(|l| l.note.clone())}</p>
        <p role="status" class="ns-account-sync">{move || login.with(|l| l.sync)}</p>
    }
}

/// `/^(0|[1-6]|std(?:[1-9]|1\d|2[0-4])x[1-6]|16x6|24x4)$/`
fn known_profile(profile: &str) -> bool {
    if matches!(profile, "0" | "1" | "2" | "3" | "4" | "5" | "6" | "16x6" | "24x4") {
        return true;
    }
    let parts = profile.strip_prefix("std").and_then(|rest| rest.split_once('x'));
    parts.is_some_and(|(packets, depth)| {
        let packets = packets.parse::<u32>().is_ok_and(|n| (1..=24).contains(&n) && n.to_string() == packets);
        packets && matches!(depth, "1" | "2" | "3" | "4" | "5" | "6")
    })
}

/// The packets a profile sets, and its depth.
fn split(profile: &str) -> (String, String) {
    match profile.split_once('x') {
        _ if profile == "0" => ("default".into(), "0".into()),
        Some((packets, depth)) if packets.starts_with("std") => (packets.into(), depth.into()),
        Some(_) => (profile.into(), "0".into()),
        None => ("auto".into(), profile.into()),
    }
}

#[derive(Clone, Default)]
struct StorageFace {
    note: String,
    usage: String,
    save: &'static str,
    busy: bool,
    ready: bool,
    changed: bool,
    review: bool,
    stop: bool,
    stopping: bool,
}

struct StorageForm {
    advanced: Rc<Advanced>,
    token: AbortSignal,
    face: RwSignal<StorageFace>,
    /// The limits offered for one decoded song, on a host that has them.
    pcm: RwSignal<Option<u64>>,
    ram_ref: NodeRef<Input>,
    disk_ref: NodeRef<Input>,
    pcm_ref: NodeRef<Select>,
    base: RefCell<Option<Value>>,
    review: RefCell<Option<Value>>,
    confirmed: Cell<bool>,
    playing: RefCell<Option<Snapshot>>,
}

impl StorageForm {
    fn new(advanced: &Rc<Advanced>) -> Self {
        let face = StorageFace {
            note: tr("正在讀取容量…", "Reading limits…").into(),
            save: tr("預覽變更", "Preview changes"),
            busy: true,
            ..StorageFace::default()
        };
        Self {
            advanced: advanced.clone(),
            token: advanced.signal(),
            face: RwSignal::new(face),
            pcm: RwSignal::new(None),
            ram_ref: NodeRef::new(),
            disk_ref: NodeRef::new(),
            pcm_ref: NodeRef::new(),
            base: RefCell::default(),
            review: RefCell::default(),
            confirmed: Cell::new(false),
            playing: RefCell::default(),
        }
    }

    fn view(self: &Rc<Self>) -> impl IntoView {
        let face = self.face;
        let read = move |field: fn(&StorageFace) -> bool| move || face.with(field);
        let locked = read(|f| f.busy || f.review || !f.ready);
        let on = |run: fn(&Rc<Self>)| {
            let form = self.clone();
            move || run(&form)
        };
        let (edited, submitted, dismissed) = (on(Self::edit), on(Self::submit), on(Self::edit));
        let (stopped, back) = (on(Self::stop), on(|form| form.advanced.open(Pane::Settings)));
        let pcm = self.pcm;
        let pcm_ref = self.pcm_ref;
        let song = move || {
            pcm.get().map(|chosen| {
                let options = (1..=4u64).map(|n| {
                    view! { <option value=n.to_string() selected=n == chosen>{n.to_string()}</option> }
                });
                view! {
                    <label class="ns-field">{tr("單曲 PCM 上限（GiB）", "PCM limit per track (GiB)")}
                        <select name="pcm" aria-describedby="ns-pcm-note" required node_ref=pcm_ref disabled=locked>
                            {options.collect_view()}</select></label>
                    <p id="ns-pcm-note">{tr("最高檔比 4 GiB 少一幀（S32 雙聲道為 8 位元組）。用量隨曲長變化，受總 RAM 和可用記憶體限制。", "The maximum is one frame below 4 GiB (8 bytes for stereo S32). Actual use depends on track length, the RAM limit and available memory.")}</p>
                }
            })
        };
        view! {
            <form on:input=move |_| edited() on:submit=move |event| { event.prevent_default(); submitted() }>
                <label class="ns-field">{tr("音訊 RAM 上限（GiB）", "Audio RAM limit (GiB)")}
                    <input name="ram" type="number" inputmode="decimal" min="0" step="any" required
                        node_ref=self.ram_ref disabled=locked/></label>
                <label class="ns-field">{tr("磁碟快取上限（GiB）", "Disk cache limit (GiB)")}
                    <input name="disk" type="number" inputmode="decimal" min="0" step="any" required
                        node_ref=self.disk_ref disabled=locked/></label>
                {song}
                <p class="ns-usage">{move || face.with(|f| f.usage.clone())}</p>
                <p>{tr("RAM 包含現播、上一首與預載。磁碟快取保留下載的原始壓縮音訊。", "RAM holds the current, previous and preloaded tracks. The disk cache stores the original compressed audio.")}</p>
                <p class="ns-storage-note" role="status">{move || face.with(|f| f.note.clone())}</p>
                <button class="ns-action" type="submit" disabled=read(|f| f.busy || !f.ready || !f.changed)>
                    {move || face.with(|f| f.save)}</button>
                <button type="button" class="ns-dismiss" hidden=read(|f| !f.review) disabled=read(|f| f.busy)
                    on:click=move |_| dismissed()>{tr("取消變更", "Cancel changes")}</button>
            </form>
            <button type="button" class="ns-stop ns-row" hidden=read(|f| !f.stop) disabled=read(|f| f.stopping)
                on:click=move |_| stopped()>{tr("停止播放以調整容量", "Stop playback to adjust limits")}</button>
            <button type="button" class="ns-row ns-return" on:click=move |_| back()>{tr("返回設定", "Back to Settings")}</button>
        }
    }

    fn live(&self) -> bool {
        self.advanced.live(&self.token)
    }

    fn say(&self, note: impl Into<String>) {
        let note = note.into();
        self.face.update(|face| face.note = note);
    }

    fn number(input: NodeRef<Input>) -> f64 {
        input.get_untracked().map_or(f64::NAN, |input| input.value_as_number())
    }

    fn song(&self) -> Option<f64> {
        let known = self.pcm.get_untracked()?;
        let select = self.pcm_ref.get_untracked();
        Some(select.and_then(|select| select.value().parse().ok()).unwrap_or(known as f64) * GIB)
    }

    fn show(&self, data: &Value) {
        let size = |key: &str| data[key].as_f64().unwrap_or(0.0) / GIB;
        for (input, key) in [(self.ram_ref, "ram_limit_bytes"), (self.disk_ref, "disk_limit_bytes")] {
            if let Some(input) = input.get_untracked() {
                input.set_value(&size(key).to_string());
            }
        }
        if let (true, Some(select)) = (self.pcm.get_untracked().is_some(), self.pcm_ref.get_untracked()) {
            select.set_value(&size("pcm_limit_bytes").to_string());
        }
        let used = if data["disk_used_bytes"].is_null() {
            &data["remaining_bytes"]
        } else {
            &data["disk_used_bytes"]
        };
        let usage = tr_format!("磁碟快取已用 {}", "Disk cache used {}", gib(used));
        self.face.update(|face| face.usage = usage);
    }

    fn load(self: &Rc<Self>) {
        let read = self.advanced.send(STORAGE, self.token.clone(), None);
        let form = self.clone();
        leptos::task::spawn_local(async move {
            let data = read.await.ok().filter(|data| {
                let sizes = ["ram_limit_bytes", "disk_limit_bytes", "disk_used_bytes"];
                sizes.iter().all(|key| safe_int(&data[*key]).is_some())
            });
            if !form.live() {
                return;
            }
            let song = data.as_ref().and_then(|data| data.get("pcm_limit_bytes")).map(|bytes| {
                safe_int(bytes).filter(|b| (1..=4).any(|n| n * GIB as u64 == *b)).map(|b| b / GIB as u64)
            });
            let Some(data) = data.filter(|_| song != Some(None)) else {
                return form.say(tr("無法讀取容量，請稍後重試。", "Could not read limits. Try again later."));
            };
            form.pcm.set(song.flatten());
            form.show(&data);
            form.base.replace(Some(data));
            let Some(app) = form.advanced.app.upgrade() else { return };
            let state = app.state();
            if !state.enabled || !state.logged_in() {
                return form.say(tr("此主機僅提供檢視。", "Read-only on this host."));
            }
            form.face.update(|face| face.ready = true);
            form.edit();
            let s = app.playback.get();
            if s.phase != Phase::Idle {
                form.say(tr(
                    "調整容量前請先停止播放。暫停仍會占用音訊記憶體。",
                    "Stop playback first. Paused tracks still occupy audio memory.",
                ));
                let can_stop = s.target.is_some() && s.pending.is_none() && s.phase.active();
                form.face.update(|face| face.stop = can_stop);
                form.playing.replace(Some(s));
            }
        });
    }

    /// Any change drops the preview it was not part of.
    fn edit(self: &Rc<Self>) {
        self.review.take();
        self.confirmed.set(false);
        let changed = self.changed();
        self.face.update(|face| {
            face.review = false;
            face.save = tr("預覽變更", "Preview changes");
            face.note = String::new();
            face.busy = false;
            face.changed = changed;
        });
    }

    fn changed(&self) -> bool {
        self.base.borrow().as_ref().is_some_and(|base| {
            let size = |key: &str| base[key].as_f64();
            Some(Self::number(self.ram_ref) * GIB) != size("ram_limit_bytes")
                || Some(Self::number(self.disk_ref) * GIB) != size("disk_limit_bytes")
                || self.song() != size("pcm_limit_bytes")
        })
    }

    fn stop(self: &Rc<Self>) {
        let Some(s) = self.playing.borrow().clone() else { return };
        let question = tr(
            "停止目前播放並釋放音訊，再調整儲存容量？",
            "Stop playback and release audio memory to adjust storage limits?",
        );
        if self.face.with_untracked(|face| face.stopping) || !confirm(question) {
            return;
        }
        self.face.update(|face| face.stopping = true);
        let body = json!({"action": "stop", "expected_target": s.target, "expected_pending_target": null});
        let stop = self.advanced.send("/api/playback/transport", self.token.clone(), Some(body));
        let form = self.clone();
        leptos::task::spawn_local(async move {
            // An uncertain stop is not repeated. The listener checks the player instead.
            if stop.await.is_ok() {
                form.advanced.refresh().await;
                let app = form.advanced.app.upgrade();
                if form.live() && app.is_some_and(|app| app.playback.get().phase == Phase::Idle) {
                    return form.advanced.open(Pane::Storage);
                }
            }
            if form.live() {
                form.say(tr(
                    "尚未確認停播，請返回檢查播放器。",
                    "Stop unconfirmed. Go back and check the player.",
                ));
            }
        });
    }

    fn submit(self: &Rc<Self>) {
        let blocked = self.face.with_untracked(|face| face.busy || !face.ready || !face.changed);
        if blocked || self.advanced.saving.get() {
            return;
        }
        let (ram, disk) = (Self::number(self.ram_ref) * GIB, Self::number(self.disk_ref) * GIB);
        let whole = |n: f64| n.is_finite() && (0.0..9_007_199_254_740_992.0).contains(&n.round());
        if !whole(ram) || !whole(disk) || ram.round() <= 0.0 {
            return self.say(tr(
                "RAM 須大於零，磁碟容量不可小於零。",
                "RAM must be positive and disk capacity cannot be negative.",
            ));
        }
        let mut values =
            json!({"ram_limit_bytes": ram.round() as u64, "disk_limit_bytes": disk.round() as u64});
        if let Some(song) = self.song() {
            values["pcm_limit_bytes"] = json!(song as u64);
        }
        let review = self.review.borrow().clone();
        if let Some(review) =
            review.as_ref().filter(|r| r["requires_confirmation"] == true && !self.confirmed.get())
        {
            self.confirmed.set(true);
            let freed = gib(&review["estimated_freed_bytes"]);
            self.say(tr_format!("將立即刪除約 {freed} 的本機音訊快取，之後重聽需要重新下載。", "This clears about {freed} of cached audio now. Tracks will download again the next time you play them."));
            return self.face.update(|face| face.save = tr("確認儲存並清除快取", "Save and clear cache"));
        }
        self.advanced.saving.set(true);
        let first = review.is_none();
        self.face.update(|face| {
            face.busy = true;
            face.note = if first {
                tr("正在檢查容量…", "Checking limits…")
            } else {
                tr("正在儲存…", "Saving…")
            }
            .into();
        });
        let (path, mut body) =
            (if first { format!("{STORAGE}/preview") } else { STORAGE.into() }, values.clone());
        if let Some(review) = &review {
            body["preview_token"] = review["preview_token"].clone();
        }
        let send = self.advanced.send(&path, self.token.clone(), Some(body));
        let form = self.clone();
        leptos::task::spawn_local(async move {
            let result = send.await;
            if !form.live() {
                return;
            }
            let result = result.and_then(|data| form.accept(data, &values, first));
            if let Err(code) = result {
                form.edit();
                form.say(match code.as_str() {
                    "stale_preview" => {
                        tr("快取內容已變更，請重新預覽。", "The cache changed. Preview again.")
                    }
                    "playback_active" => {
                        tr("請先停止播放並等候下載結束。", "Stop playback and wait for downloads to finish.")
                    }
                    "invalid_limits" => tr("主機無法套用此容量。", "The host cannot apply these limits."),
                    _ => tr(
                        "未確認儲存結果，請重新開啟此頁檢查。",
                        "Save unconfirmed. Reopen this page to check.",
                    ),
                });
            }
            form.advanced.saving.set(false);
            form.face.update(|face| face.busy = false);
        });
    }

    /// Take a preview or a saved result, only if it repeats exactly what was asked.
    fn accept(self: &Rc<Self>, data: Value, values: &Value, first: bool) -> Result<(), String> {
        let prefix = if first { "requested_" } else { "" };
        let same = ["ram_limit_bytes", "disk_limit_bytes", "pcm_limit_bytes"].iter().all(|key| {
            data.get(format!("{prefix}{key}")).and_then(safe_int) == values.get(*key).and_then(safe_int)
        });
        let wrong = || "unknown".to_owned();
        if !same {
            return Err(wrong());
        }
        if !first {
            self.show(&data);
            let failed = data["failures"].as_array().is_some_and(|failures| !failures.is_empty());
            self.base.replace(Some(data));
            self.edit();
            self.say(if failed {
                tr("已儲存，部分快取未能清除。", "Saved. Some cached files could not be removed.")
            } else {
                tr("已儲存容量設定。", "Storage limits saved.")
            });
            return Ok(());
        }
        let token = data["preview_token"].as_str().unwrap_or_default();
        let sound = token.len() == 64 && token.bytes().all(|c| matches!(c, b'0'..=b'9' | b'a'..=b'f'));
        let clears = data["requires_confirmation"].as_bool().filter(|_| sound).ok_or_else(wrong)?;
        let note = if clears {
            let (freed, left) =
                (gib(&data["estimated_freed_bytes"]), gib(&data["estimated_remaining_bytes"]));
            tr_format!("預計釋放 {freed}，剩餘 {left}。", "Expected to free {freed}, leaving {left}.")
        } else {
            tr("不需刪除現有快取。", "No cached audio needs to be removed.").into()
        };
        self.face.update(|face| {
            face.review = true;
            face.note = note;
            face.save =
                if clears { tr("繼續確認", "Continue") } else { tr("儲存設定", "Save settings") };
        });
        self.review.replace(Some(data));
        Ok(())
    }
}
