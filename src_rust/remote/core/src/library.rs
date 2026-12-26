//! The personal library kept by the player, for this visit and this login only.
//!
//! Synced libraries check once per visit. Online-only players can serve one shelf
//! at a time. An uncertain write is never repeated.

use crate::catalog::{id_text, Image, Shelves};
use crate::io::{AbortHandle, AbortSignal, Body, Host, Method, Request, RequestError};
use crate::json::{safe_int, truthy};
use crate::language::tr;
use crate::nuc_cache::Shelf;
use crate::tr_format;
use futures::future::{ready, FutureExt, LocalBoxFuture, Shared};
use serde_json::{json, Value};
use std::cell::{Cell, RefCell};
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

pub const ENDPOINT: &str = "/api/settings/tidal-library";

/// The login and library facts carried by the playback status.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct HostState {
    pub enabled: bool,
    /// None until the host has said.
    pub logged: Option<bool>,
    pub account: Option<String>,
    pub epoch: Option<String>,
    pub session_host: bool,
    pub library_status: Option<String>,
    pub library_owner: Option<String>,
    pub can_start: bool,
    pub account_sync: Option<String>,
    pub logout_failed: bool,
    pub warning: String,
}

impl HostState {
    pub fn logged_in(&self) -> bool {
        self.logged == Some(true)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Kind {
    /// A playlist is gone from TIDAL.
    Deleted,
    Logout,
    /// Whether the player may play, or whose collection it shows, has changed.
    Mode,
    Edit,
    State,
    Refresh,
}

/// Tells the pages what they show is out of date.
#[derive(Clone, Debug)]
pub struct Invalidation {
    pub kind: Kind,
    pub info: Option<Rc<Value>>,
    pub change: Option<Value>,
}

type Code = String;
type Reply = Result<Rc<Value>, Code>;
/// Work several parts of a visit wait for.
type Awaited<T> = Shared<LocalBoxFuture<'static, T>>;

#[derive(Clone, PartialEq, Eq)]
struct Identity {
    account: String,
    owner: String,
    mode: Option<String>,
    revision: u64,
}

impl Identity {
    fn of(body: &Value) -> Option<Self> {
        let name = |key: &str| body[key].as_str().filter(|s| !s.is_empty()).map(str::to_owned);
        Some(Self {
            account: name("account")?,
            owner: name("owner")?,
            mode: name("mode"),
            revision: safe_int(&body["revision"])?,
        })
    }

    fn same(&self, other: &Self) -> bool {
        self.account == other.account && self.owner == other.owner
    }
}

/// One complete read of the library, shared by visits that overlap.
struct Check {
    info: Identity,
    response: Awaited<Reply>,
    /// The host announced this very check as ready.
    ready: Cell<bool>,
}

/// One visit to the Collection.
struct Visit {
    check: RefCell<Option<Rc<Check>>>,
    /// The player's own copy, which can be shown before the check ends.
    ram: Cell<bool>,
    fallback: RefCell<Option<Image>>,
    error: RefCell<Option<Code>>,
    first: RefCell<Option<Awaited<Result<(), Code>>>>,
    done: RefCell<Option<Awaited<()>>>,
}

#[derive(Default)]
struct State {
    session: AbortHandle,
    scope: Option<HostState>,
    state: Option<Rc<Value>>,
    image: Option<Image>,
    visit: Option<Rc<Visit>>,
    observed: Option<String>,
    hearts: HashMap<String, u64>,
    removing: HashSet<String>,
    /// The revision every membership below was replaced at.
    membership: Option<u64>,
    #[cfg(feature = "collection")]
    pub(crate) edition: crate::edition::Plan,
}

pub(crate) struct Shell {
    host: Rc<dyn Host>,
    now: Rc<dyn Fn() -> HostState>,
    invalidate: Rc<dyn Fn(Invalidation)>,
    state: RefCell<State>,
}

#[derive(Clone)]
pub struct Library(pub(crate) Rc<Shell>);

/// A request that is not the usual JSON to the library endpoint.
pub(crate) struct Upload {
    pub path: String,
    pub headers: Vec<(&'static str, String)>,
    pub body: Body,
    /// What a refused upload means.
    pub refused: (u16, &'static str),
}

fn changed() -> Code {
    "account_changed".into()
}

fn invalid_scope(code: &str) -> bool {
    matches!(
        code,
        "account_changed"
            | "market_changed"
            | "unauthorized"
            | "library_choice_required"
            | "outside_session"
            | "login_required"
    )
}

fn stale(code: &str) -> bool {
    matches!(code, "stale_revision" | "busy" | "account_changed" | "library_choice_required")
}

fn lists(body: &Value, key: &str) -> bool {
    let playlists = body["collection"]["playlists"].as_array();
    playlists.is_none_or(|lists| lists.iter().any(|p| p["key"] == key))
}

/// What a reason means to the listener.
pub fn explain(code: &str) -> String {
    match code {
        "account_changed" => tr("帳號已變更，請重新開啟設定。", "Account changed. Reopen Settings."),
        "stale_revision" => {
            tr("歌單已變更，請離開後再進入收藏。", "Playlist changed. Reopen your collection.")
        }
        "busy" => tr("其他操作進行中，請稍後再試。", "Another operation is in progress. Try again later."),
        "missing_mapping" => tr("無法確認歌單對應。", "Could not match the playlist."),
        "playlist_not_editable" => {
            tr("無法確認歌單擁有權或版本。", "Could not verify playlist ownership or version.")
        }
        "library_choice_required" => tr("請先到設定核對收藏。", "Check your collection in Settings first."),
        "login_required" => tr("請先重新登入。", "Sign in again first."),
        "unauthorized" => tr(
            "授權已失效，請使用原帳號重新登入。",
            "Authorization expired. Sign back in with the original account.",
        ),
        "market_changed" => tr("帳號地區已變更。", "Account region changed."),
        "timeout" => tr("連線逾時", "Connection timed out"),
        "unavailable" => tr("TIDAL 已確認無法使用", "Unavailable on TIDAL"),
        "missing_id" => tr("缺少 ID", "Missing ID"),
        "invalid_id" => tr("ID 格式錯誤", "Invalid ID"),
        "already_present" => tr("歌單已經有這首歌曲。", "Already in this playlist."),
        "storage_unavailable" => tr("本機儲存無法使用。", "Local storage unavailable."),
        "save_failed" => tr("尚未成功儲存到本機。", "Could not save locally."),
        "unresolved_playlist" => {
            tr("歌單有未解決的位置，請先核對。", "Check unresolved playlist positions first.")
        }
        "incomplete_page" => tr(
            "TIDAL 回覆缺頁，未確認完整收藏。",
            "TIDAL returned incomplete results. Collection unverified.",
        ),
        "incomplete" => tr("收藏資料不完整。", "Incomplete collection data."),
        "read_failed" => tr("無法讀取收藏。", "Could not read collection."),
        "revision_changed" => tr("讀取期間收藏已變更。", "Collection changed while loading."),
        "availability_unknown" => tr("未確認是否可用。", "Availability unknown."),
        "availability_changed" => tr("可用狀態已變更。", "Availability changed."),
        "unsupported_metadata" => tr(
            "歌單資料無法保存，請修正後再核對。",
            "Could not save playlist data. Correct it and check again.",
        ),
        "unsupported_operation" => tr("TIDAL 不支援這項變更。", "TIDAL does not support this change."),
        "unconfirmed" => tr("未確認變更結果。", "Change unconfirmed."),
        "request_failed" => tr("未確認請求結果。", "Request unconfirmed."),
        "invalid_request" => tr("請確認輸入內容。", "Check your input."),
        "rate_limited" => {
            tr("TIDAL 限制請求次數，請稍後再試。", "TIDAL rate limit reached. Try again later.")
        }
        "" => tr("未能確認結果。", "Result unconfirmed."),
        other => other,
    }
    .into()
}

/// One problem row, naming only what the host sent.
pub fn issue_text(issue: &Value, explain: &dyn Fn(&str) -> String) -> String {
    let kind = match issue["kind"].as_str() {
        Some("track") => tr("歌曲", "Tracks"),
        Some("album") => tr("專輯", "Albums"),
        Some("artist") => tr("歌手", "Artists"),
        Some("playlist") => tr("歌單", "Playlists"),
        _ => "",
    };
    let position = safe_int(&issue["position"]).filter(|&n| n > 0);
    let id = Some(id_text(&issue["id"])).filter(|id| !id.is_empty());
    let parts = [
        issue["playlist_key"].as_str().unwrap_or_default().to_owned(),
        position.map(|n| tr_format!("第 {n} 首", "Track {n}")).unwrap_or_default(),
        kind.to_owned(),
        id.map(|id| format!("#{id}")).unwrap_or_default(),
        explain(issue["reason"].as_str().unwrap_or_default()),
    ];
    parts.into_iter().filter(|part| !part.is_empty()).collect::<Vec<_>>().join(" · ")
}

impl Library {
    pub fn new(
        host: Rc<dyn Host>,
        now: Rc<dyn Fn() -> HostState>,
        invalidate: Rc<dyn Fn(Invalidation)>,
    ) -> Self {
        Self(Rc::new(Shell { host, now, invalidate, state: RefCell::default() }))
    }

    pub(crate) fn host_state(&self) -> HostState {
        (self.0.now)()
    }

    fn tell(&self, kind: Kind, info: Option<Rc<Value>>, change: Option<&Value>) {
        (self.0.invalidate)(Invalidation { kind, info, change: change.cloned() });
    }

    /// Whether this player may start music under its library's rules.
    pub fn can_play(&self) -> bool {
        let host = self.host_state();
        if !enabled(&host) {
            return true;
        }
        let known = self.current().map(|state| state["can_start"].clone()).filter(|v| !v.is_null());
        host.logged_in() && known.map_or(host.can_start, |v| v == true)
    }

    fn available(&self) -> bool {
        self.can_play() || self.current().is_some_and(|state| state["status"] == "unbound")
    }

    pub fn current(&self) -> Option<Rc<Value>> {
        self.0.state.borrow().state.clone()
    }

    /// Aborted once this login or library is no longer the current one.
    pub fn scope(&self) -> AbortSignal {
        self.0.state.borrow().session.signal()
    }

    pub fn removing(&self, key: &str) -> bool {
        self.0.state.borrow().removing.contains(key)
    }

    fn reset(&self) {
        let old = {
            let mut state = self.0.state.borrow_mut();
            let (scope, observed) = (state.scope.take(), state.observed.take());
            std::mem::replace(&mut *state, State { scope, observed, ..State::default() })
        };
        old.session.abort();
    }

    pub fn dispose(&self) {
        self.reset();
    }

    /// Whether a transfer causes the status changes now arriving.
    fn busy(&self) -> bool {
        #[cfg(feature = "collection")]
        return self.0.state.borrow().edition.busy();
        #[cfg(not(feature = "collection"))]
        false
    }

    fn forget_plan(&self) {
        #[cfg(feature = "collection")]
        self.0.state.borrow_mut().edition.reset();
    }

    #[cfg(feature = "collection")]
    pub(crate) fn plan<T>(&self, work: impl FnOnce(&mut crate::edition::Plan) -> T) -> T {
        work(&mut self.0.state.borrow_mut().edition)
    }

    /// Follow the login and library in an accepted status.
    pub fn observe(&self) {
        let host = self.host_state();
        let scope = HostState {
            enabled: host.enabled,
            logged: host.logged,
            account: host.account.clone(),
            library_owner: host.library_owner.clone(),
            epoch: host.epoch.clone(),
            ..HostState::default()
        };
        let status = host.library_status.clone().filter(|s| !s.is_empty());
        let previous = self.0.state.borrow().scope.clone();
        if previous.as_ref() != Some(&scope) {
            self.reset();
            self.0.state.borrow_mut().scope = Some(scope);
            self.0.state.borrow_mut().observed = status.clone();
            if previous.is_some() && host.enabled && (status.is_some() || !host.logged_in()) {
                self.tell(Kind::Mode, None, None);
            }
            return;
        }
        let (observed, current, check) = {
            let state = self.0.state.borrow();
            let check = state.visit.as_ref().and_then(|visit| visit.check.borrow().clone());
            (state.observed.clone(), state.state.clone(), check)
        };
        let known = current.as_ref().and_then(|body| Identity::of(body));
        let first = observed.as_deref() == Some("initial")
            && status.as_deref() == Some("ready")
            && host.logged_in()
            && host.can_start
            && current.as_ref().is_some_and(|body| body["status"] == "initial" && body["mode"] == "sync");
        let mine = check.as_ref().filter(|check| {
            check.info.mode.as_deref() == Some("sync")
                && known.as_ref().is_some_and(|id| id.same(&check.info))
        });
        if let Some(check) = mine.filter(|_| first) {
            // A heart can advance this owner's revision before ready, and the host says
            // ready before the first complete collection arrives.
            check.ready.set(true);
        } else if observed != status && !self.busy() {
            let shown = current.as_ref().and_then(|body| body["status"].as_str());
            let settled = |s: &Option<String>| matches!(s.as_deref(), Some("ready" | "daily_failed"));
            let announced = check.is_some_and(|check| check.ready.get());
            if (announced || shown != status.as_deref()) && !(settled(&observed) && settled(&status)) {
                // Another phone changed the library without a new playback epoch. Even a
                // first read that has no revision yet must go.
                self.reset();
                self.0.state.borrow_mut().observed = status;
                return self.tell(Kind::Mode, None, None);
            }
        }
        self.0.state.borrow_mut().observed = status;
    }

    /// The host confirmed a logout asked for under `scope`. A revoked account can be
    /// replaced without any other sign in the playback status.
    pub fn released(&self, scope: &AbortSignal) {
        if scope.same(&self.scope()) {
            self.reset();
            let kind = if self.host_state().logged_in() { Kind::Logout } else { Kind::Mode };
            self.tell(kind, None, None);
        }
    }

    /// Send at once. The reply is refused if the login changed meanwhile.
    fn send(
        &self,
        payload: Option<Value>,
        upload: Option<Upload>,
        path: &str,
    ) -> LocalBoxFuture<'static, Reply> {
        let (signal, identity) = {
            let state = self.0.state.borrow();
            (state.session.signal(), state.state.as_ref().and_then(|body| Identity::of(body)))
        };
        let writes = payload.is_some();
        if writes && identity.is_none() {
            return ready(Err(changed())).boxed_local();
        }
        let refused = upload.as_ref().map(|upload| upload.refused);
        let mut request = Request::get(path, if writes { 180_000 } else { 15_000 }, signal.clone());
        if let Some(upload) = upload {
            request.method = Method::Post;
            request.url = upload.path;
            request.headers = upload.headers;
            request.body = upload.body;
        } else if let (Some(mut payload), Some(identity)) = (payload, &identity) {
            payload["account"] = json!(identity.account);
            payload["owner"] = json!(identity.owner);
            request.method = Method::Post;
            request.body = Body::Json(payload);
        }
        let reply = self.0.host.request(request);
        let this = self.clone();
        async move {
            let reply = reply.await;
            if signal.aborted() {
                return Err(changed());
            }
            let failed = || "request_failed".to_owned();
            let reply =
                reply.map_err(|e| if e == RequestError::Timeout { "timeout".into() } else { failed() })?;
            let body = reply.json().ok_or_else(failed)?;
            let now = this.current().and_then(|state| Identity::of(&state));
            if writes && !now.zip(identity).is_some_and(|(now, then)| now.same(&then)) {
                return Err(changed());
            }
            if !reply.ok() || body["ok"] != true {
                let named =
                    refused.filter(|(status, _)| *status == reply.status).map(|(_, code)| code.to_owned());
                let sent = body["error"].as_str().filter(|code| !code.is_empty()).map(str::to_owned);
                return Err(named.or(sent).unwrap_or_else(failed));
            }
            Ok(Rc::new(body))
        }
        .boxed_local()
    }

    /// Take a reply as the library's state, unless it is older than what is known.
    pub(crate) fn commit(&self, body: Rc<Value>, mut kind: Kind, change: Option<&Value>) -> Reply {
        let host = self.host_state();
        let current = self.current();
        let known = current.as_ref().and_then(|state| Identity::of(state));
        let signed_out =
            matches!(body["status"].as_str(), Some("unbound" | "reauth_required" | "login_required"));
        let next = Identity::of(&body).filter(|next| {
            let owner = host.library_owner.as_ref().filter(|owner| !owner.is_empty());
            (!host.logged_in() || host.account.as_ref() == Some(&next.account))
                && owner.is_none_or(|owner| *owner == next.owner)
                && (host.logged_in() || signed_out)
                && known.as_ref().is_none_or(|known| known.same(next))
        });
        let next = next.ok_or_else(changed)?;
        let older = known.as_ref().is_some_and(|known| next.revision < known.revision);
        let collection = truthy(&body["collection"]);
        if collection {
            let lists = ["tracks", "albums", "artists", "playlists"];
            if !lists.iter().all(|key| body["collection"][*key].is_array()) {
                return Err("request_failed".into());
            }
            let online = body["mode"] == "off" || body["status"] == "initial";
            if online && !truthy(&body["checked"]) && body["collection_complete"] != true {
                return self.commit_partial(body, next, known, current, older, kind, change);
            }
        }
        let kept = |state: Option<Rc<Value>>| state.ok_or_else(changed);
        if older {
            return kept(current);
        }
        {
            let mut state = self.0.state.borrow_mut();
            if collection {
                state.image = Some(Image::new(body.clone()));
            } else if let (Some(known), Some(old)) = (&known, &current) {
                if known.mode != next.mode
                    || old["can_start"] != body["can_start"]
                    || next.revision > known.revision
                {
                    state.image = None;
                    kind = Kind::Mode;
                }
            }
            if collection || (kind == Kind::Mode && !truthy(&body["pending_mode"])) {
                state.membership = Some(next.revision);
                state.hearts.clear();
            }
            state.state = Some(body.clone());
        }
        self.tell(kind, Some(body.clone()), change);
        Ok(body)
    }

    /// A reply without the whole collection proves one edit. A newer edit of something
    /// else replaces the page it came with, but not the edit itself.
    #[allow(clippy::too_many_arguments)]
    fn commit_partial(
        &self,
        body: Rc<Value>,
        next: Identity,
        known: Option<Identity>,
        current: Option<Rc<Value>>,
        older: bool,
        mut kind: Kind,
        change: Option<&Value>,
    ) -> Reply {
        let current = current.ok_or_else(changed)?;
        {
            let mut state = self.0.state.borrow_mut();
            if let Some(change) = change.filter(|change| change["type"] != "playlist") {
                let key =
                    format!("{}:{}", change["type"].as_str().unwrap_or_default(), id_text(&change["id"]));
                if Some(next.revision) <= state.hearts.get(&key).copied().or(state.membership) {
                    return Ok(current);
                }
                state.hearts.insert(key, next.revision);
            } else if older {
                return Ok(current);
            }
            if !older {
                // A new deployment or owner ends what was known of any membership.
                if known.is_none_or(|known| known.mode != next.mode) {
                    kind = Kind::Mode;
                    state.membership = Some(next.revision);
                    state.hearts.clear();
                }
                let mut partial = (*body).clone();
                partial["collection_complete"] = json!(false);
                let partial = Rc::new(partial);
                state.image = Some(Image::new(partial.clone()));
                state.state = Some(partial);
            }
        }
        self.tell(kind, None, change);
        self.current().ok_or_else(changed)
    }

    /// Read the library's state, without its collection.
    pub fn inspect(&self) -> LocalBoxFuture<'static, Reply> {
        let scope = self.scope();
        let reply = self.send(None, None, ENDPOINT);
        let this = self.clone();
        async move {
            let info = reply.await?;
            if !scope.same(&this.scope()) {
                return Err(changed());
            }
            this.commit(info, Kind::State, None)
        }
        .boxed_local()
    }

    pub(crate) fn post(&self, payload: Value, upload: Option<Upload>) -> LocalBoxFuture<'static, Reply> {
        let scope = self.scope();
        let refresh = payload["action"] == "refresh";
        let reply = self.send(Some(payload), upload, ENDPOINT);
        let this = self.clone();
        async move {
            let error = match reply.await {
                Ok(body) => return Ok(body),
                Err(error) => error,
            };
            #[cfg(feature = "collection")]
            let outdated = stale(&error) || crate::edition::stale(&error);
            #[cfg(not(feature = "collection"))]
            let outdated = stale(&error);
            if outdated && scope.same(&this.scope()) {
                this.forget_plan();
                if let Err(status) = this.inspect().await {
                    if refresh && invalid_scope(&status) {
                        return Err(status);
                    }
                }
            }
            Err(error)
        }
        .boxed_local()
    }

    fn visiting(&self, visit: &Rc<Visit>) -> bool {
        self.0.state.borrow().visit.as_ref().is_some_and(|current| Rc::ptr_eq(current, visit))
    }

    /// Open the Collection. A quick return joins a check still running, but never takes
    /// a finished one as proof.
    pub fn enter_collection(&self) -> LocalBoxFuture<'static, ()> {
        let running = {
            let state = self.0.state.borrow();
            state.visit.as_ref().and_then(|visit| visit.check.borrow().clone())
        };
        let visit = Rc::new(Visit {
            check: RefCell::new(running),
            ram: Cell::new(false),
            fallback: RefCell::default(),
            error: RefCell::default(),
            first: RefCell::default(),
            done: RefCell::default(),
        });
        self.0.state.borrow_mut().visit = Some(visit.clone());
        let reply = self.send(None, None, &format!("{ENDPOINT}/collection"));
        let info: Rc<RefCell<Option<Identity>>> = Rc::default();
        let first = {
            let (this, visit, info) = (self.clone(), visit.clone(), info.clone());
            async move {
                let body = reply.await?;
                if this.visiting(&visit) {
                    *info.borrow_mut() = Some(this.show_first(&visit, body)?);
                }
                Ok(())
            }
            .boxed_local()
            .shared()
        };
        *visit.first.borrow_mut() = Some(first.clone());
        let done = {
            let (this, visit) = (self.clone(), visit.clone());
            async move {
                let result = async {
                    first.await?;
                    let info = info.borrow_mut().take();
                    match info.filter(|_| this.visiting(&visit)) {
                        Some(info) => this.check(&visit, info).await,
                        None => Ok(()),
                    }
                }
                .await;
                if let Err(error) = result {
                    if this.visiting(&visit) {
                        this.fail(&visit, error);
                    }
                }
                *visit.check.borrow_mut() = None;
                *visit.fallback.borrow_mut() = None;
            }
            .boxed_local()
            .shared()
        };
        *visit.done.borrow_mut() = Some(done.clone());
        self.0.host.spawn(done.clone().boxed_local());
        done.boxed_local()
    }

    /// Show the player's own copy while the check runs, if it has one.
    fn show_first(&self, visit: &Visit, body: Rc<Value>) -> Result<Identity, Code> {
        let copy = truthy(&body["collection"]);
        let sound = body["mode"] == "sync"
            && body["can_start"] == true
            && matches!(body["status"].as_str(), Some("ready" | "daily_failed"))
            && body["collection_complete"] == true
            && body["checked"] == false;
        if copy && !sound {
            return Err(changed());
        }
        let info = self.commit(body.clone(), Kind::State, None)?;
        if !self.available() {
            return Err(match info["status"].as_str() {
                Some("reauth_required") => "unauthorized",
                Some("login_required") => "login_required",
                _ => "library_choice_required",
            }
            .into());
        }
        let identity = Identity::of(&info).ok_or_else(changed)?;
        // An edit can have supplied a newer collection before this reply arrived. Keep
        // showing it while the check finishes.
        let image = self.0.state.borrow().image.clone();
        visit.ram.set(copy && image.is_some() && info["mode"] == "sync");
        // Other libraries still wait for this visit's own check. Only a complete result of
        // the same revision may stand in for it after a passing failure.
        let kept = (body["mode"] == "off" && truthy(&body["can_start"]))
            || (body["mode"] == "local" && truthy(&body["storage_available"]));
        let same = |image: &Image| image.complete() && Identity::of(&image.body) == Identity::of(&body);
        *visit.fallback.borrow_mut() = image.filter(|image| kept && same(image));
        Ok(identity)
    }

    async fn check(&self, visit: &Rc<Visit>, info: Identity) -> Result<(), Code> {
        if self.shelf_identity().as_ref() == Some(&info) {
            return Ok(());
        }
        let running = visit.check.borrow().clone().filter(|check| check.info == info);
        let check = running.unwrap_or_else(|| {
            let response = self.post(json!({"action": "refresh"}), None).shared();
            Rc::new(Check { info, response, ready: Cell::new(false) })
        });
        *visit.check.borrow_mut() = Some(check.clone());
        let result = check.response.clone().await?;
        let confirmed = result["status"] == "ready"
            && result["mode"] == "sync"
            && result["can_start"] == true
            && result["checked"] == true
            && result["collection_complete"] == true;
        if check.ready.get() && !confirmed {
            return Err(changed());
        }
        if self.visiting(visit) {
            self.commit(result, Kind::Refresh, None)?;
        }
        Ok(())
    }

    fn fail(&self, visit: &Visit, error: Code) {
        *visit.error.borrow_mut() = Some(error.clone());
        let available = self.available();
        let mut state = self.0.state.borrow_mut();
        let current = state.state.as_ref().and_then(|body| Identity::of(body));
        let fallback = visit.fallback.borrow();
        let unchanged = |image: &Image| {
            fallback.as_ref().is_some_and(|kept| Rc::ptr_eq(&kept.body, &image.body))
                && Identity::of(&image.body) == current
                && matches!(error.as_str(), "busy" | "request_failed" | "timeout")
        };
        let usable = state.image.as_ref().is_some_and(|image| visit.ram.get() || unchanged(image));
        if !usable || !available || invalid_scope(&error) {
            state.image = None;
        } else if let Some(image) = &mut state.image {
            // Another phone checking the same library is not a failure.
            image.checked = false;
            image.refresh_failed = error != "busy";
            image.reason = Some(error);
        }
    }

    /// Resolves once this visit's check has ended, however it ended.
    pub fn settled(&self) -> LocalBoxFuture<'static, ()> {
        let done = {
            let state = self.0.state.borrow();
            state.visit.as_ref().and_then(|visit| visit.done.borrow().clone())
        };
        done.map_or_else(|| ready(()).boxed_local(), |done| done.boxed_local())
    }

    pub fn artist_artwork(&self, account: &str, id: &str) -> Option<String> {
        if !self.enabled() {
            return None;
        }
        let state = self.0.state.borrow();
        let body = &state.image.as_ref()?.body;
        let artists = body["collection"]["artists"].as_array().filter(|_| body["account"] == account)?;
        let row = artists.iter().find(|row| id_text(&row["id"]) == id)?;
        let tidal = row.get("source").is_none_or(|source| source == "tidal");
        let url =
            ["image_url", "cover"].iter().filter_map(|key| row[*key].as_str()).find(|url| !url.is_empty());
        url.filter(|_| tidal).map(str::to_owned)
    }

    /// Change one heart or playlist. Never sent twice, whatever happens to the reply.
    pub async fn edit(&self, change: Value) -> Result<(), Code> {
        let playlist = change["type"] == "playlist";
        if self.current().is_none() {
            if playlist {
                return Err("stale_revision".into());
            }
            self.inspect().await?;
        }
        if !self.available() {
            return Err("library_choice_required".into());
        }
        let mut payload = change.clone();
        payload["action"] = json!("edit");
        if playlist && matches!(change["op"].as_str(), Some("delete" | "unfollow")) {
            return self.remove(change, payload).await;
        }
        let result = self.post(payload, None).await?;
        self.commit(result, Kind::Edit, Some(&change)).map(drop)
    }

    async fn remove(&self, change: Value, payload: Value) -> Result<(), Code> {
        let key = change["key"].as_str().unwrap_or_default().to_owned();
        let state = self.current().ok_or("stale_revision")?;
        let revision = safe_int(&change["revision"]);
        if !self.host_state().logged_in() || revision.is_none() || revision != safe_int(&state["revision"]) {
            return Err("stale_revision".into());
        }
        if !self.0.state.borrow_mut().removing.insert(key.clone()) {
            return Err("busy".into());
        }
        let scope = self.scope();
        // After a failure the collection stays as shown. Only a new visit may find out
        // what an uncertain write did.
        let result = self.send(Some(payload), None, ENDPOINT).await;
        let result = result.and_then(|result| self.confirm_removal(&change, &key, revision, result));
        if scope.same(&self.scope()) {
            self.0.state.borrow_mut().removing.remove(&key);
        }
        result
    }

    fn confirm_removal(
        &self,
        change: &Value,
        key: &str,
        revision: Option<u64>,
        result: Rc<Value>,
    ) -> Result<(), Code> {
        let state = self.current().ok_or_else(changed)?;
        let after = safe_int(&result["revision"]);
        let scoped = change["ticket"].as_str().is_some_and(|s| !s.is_empty())
            && state["mode"] == "off"
            && result["removed_key"] == key;
        if result["mode"] != state["mode"]
            || after <= revision
            || (result["collection_complete"] != true && !scoped)
            || lists(&result, key)
        {
            return Err("unconfirmed".into());
        }
        let latest = self.commit(result.clone(), Kind::Edit, Some(change))?;
        // A newer collection may already be shown. The confirmed deletion still retires
        // the playlist's catalog ID, which is not its key.
        if change["op"] == "delete" {
            self.tell(Kind::Deleted, Some(result), None);
        }
        let image = self.0.state.borrow().image.clone();
        let gone = image.is_some_and(|image| {
            image.complete() && Identity::of(&image.body) == Identity::of(&latest) && !lists(&image.body, key)
        });
        if safe_int(&latest["revision"]) > after && gone {
            self.tell(Kind::Edit, None, Some(change));
        }
        Ok(())
    }
}

fn enabled(host: &HostState) -> bool {
    host.enabled
        && (host.library_status.as_ref().is_some_and(|s| !s.is_empty())
            || (host.session_host && host.logged == Some(false)))
}

impl Shelves for Library {
    fn enabled(&self) -> bool {
        enabled(&self.host_state())
    }

    fn snapshot(&self) -> LocalBoxFuture<'static, Result<Image, String>> {
        self.read_collection(None)
    }

    fn shelf(&self, shelf: Shelf, key: Option<String>) -> LocalBoxFuture<'static, Result<Image, String>> {
        self.read_collection(Some((shelf, key)))
    }
}

impl Library {
    fn shelf_identity(&self) -> Option<Identity> {
        let state = self.current()?;
        if state["shelf_reads"] == true
            && state["mode"] == "off"
            && state["status"] == "off_confirmed"
            && state["can_start"] == true
            && self.available()
        {
            Identity::of(&state)
        } else {
            None
        }
    }

    /// A shelf never becomes the complete image used to confirm writes.
    async fn read_shelf(&self, info: Identity, shelf: Shelf, key: Option<String>) -> Result<Image, Code> {
        let name = match shelf {
            Shelf::Songs => "tracks",
            Shelf::Albums => "albums",
            Shelf::Artists => "artists",
            Shelf::Playlists if key.is_some() => "playlist",
            Shelf::Playlists => "playlists",
        };
        let mut query = json!({"action": "shelf", "shelf": name, "revision": info.revision});
        if let Some(key) = &key {
            query["key"] = json!(key);
        }
        let body = self.post(query, None).await?;
        if self.shelf_identity().as_ref() != Some(&info)
            || Identity::of(&body).as_ref() != Some(&info)
            || body["shelf"] != name
            || !body["shelf_complete"].is_boolean()
            || body["collection_complete"] != false
            || body["status"] != "off_confirmed"
            || body["can_start"] != true
        {
            return Err(changed());
        }
        if let Some(key) = key {
            let lists = body["collection"]["playlists"].as_array().ok_or_else(changed)?;
            if lists.len() != 1 || lists[0]["key"] != key {
                return Err(changed());
            }
        }
        Ok(Image::new(body))
    }

    fn read_collection(
        &self,
        selection: Option<(Shelf, Option<String>)>,
    ) -> LocalBoxFuture<'static, Result<Image, String>> {
        let this = self.clone();
        let visit = self.0.state.borrow().visit.clone();
        async move {
            if let Some(visit) = &visit {
                let first = visit.first.borrow().clone();
                if let Some(first) = first {
                    first.await?;
                }
                let done = visit.done.borrow().clone();
                if let Some(done) = done.filter(|_| !visit.ram.get()) {
                    done.await;
                }
            }
            let current =
                visit.as_ref().map_or_else(|| this.0.state.borrow().visit.is_none(), |v| this.visiting(v));
            if !current {
                return Err(changed());
            }
            if let (Some((shelf, key)), Some(info)) = (selection, this.shelf_identity()) {
                let image = this.read_shelf(info, shelf, key).await?;
                if visit.as_ref().is_some_and(|v| !this.visiting(v)) {
                    return Err(changed());
                }
                return Ok(image);
            }
            let available = this.available();
            let image = this.0.state.borrow().image.clone().filter(|_| available);
            let Some(mut image) = image else {
                let failed = visit.and_then(|visit| visit.error.borrow().clone());
                let missing = if available { "stale_revision" } else { "library_choice_required" };
                return Err(failed.unwrap_or_else(|| missing.into()));
            };
            // An edit redraws the shelf with a new collection while this visit may still
            // wait for a newer one from another phone.
            if visit.is_some_and(|v| v.ram.get() && v.check.borrow().is_some())
                && image.body["mode"] == "sync"
            {
                image.checked = false;
                image.checking = true;
            }
            Ok(image)
        }
        .boxed_local()
    }
}
