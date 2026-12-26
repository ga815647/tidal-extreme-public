//! The hearts. One read of this account's favorites serves the player, menus and pages.

use crate::catalog::{id_text, Shelves};
use crate::io::{AbortHandle, AbortSignal, Host, Request, Response};
use crate::language::tr;
use crate::library::Library;
use crate::listen::{Listeners, Subscription};
use crate::tr_format;
use futures::future::FutureExt;
use serde_json::{json, Value};
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum Heart {
    Track,
    Album,
    Artist,
}

impl Heart {
    pub fn wire(self) -> &'static str {
        match self {
            Self::Track => "track",
            Self::Album => "album",
            Self::Artist => "artist",
        }
    }

    pub fn read(kind: &Value) -> Option<Self> {
        [Self::Track, Self::Album, Self::Artist].into_iter().find(|heart| kind == heart.wire())
    }

    fn noun(self) -> &'static str {
        match self {
            Self::Track => tr("歌曲", "track"),
            Self::Album => tr("專輯", "album"),
            Self::Artist => tr("歌手", "artist"),
        }
    }
}

type Key = (Heart, String);

/// What one heart button shows.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Shown {
    pub visible: bool,
    pub disabled: bool,
    /// None while the host has not said.
    pub selected: Option<bool>,
    pub label: String,
}

#[derive(Default)]
struct Known {
    present: HashSet<Key>,
    absent: HashSet<Key>,
    /// Whatever is not present is absent.
    complete: bool,
}

#[derive(Default)]
struct State {
    owner: Option<String>,
    known: Option<Known>,
    /// Verified single shelves, which may be newer than the initial ID request.
    shelves: HashMap<Heart, HashSet<String>>,
    reading: Option<AbortHandle>,
    /// Replies from before the last change of account are ignored.
    serial: u64,
    pending: HashSet<Key>,
    confirmed: HashMap<Key, bool>,
}

struct Shell {
    host: Rc<dyn Host>,
    account: Rc<dyn Fn() -> Option<String>>,
    library: Option<Library>,
    invalidate: Rc<dyn Fn(Heart)>,
    notice: Rc<dyn Fn(&str)>,
    state: RefCell<State>,
    changes: Listeners<()>,
}

#[derive(Clone)]
pub struct Favorites(Rc<Shell>);

fn valid(id: &str) -> bool {
    (1..=19).contains(&id.len()) && !id.starts_with('0') && id.bytes().all(|c| c.is_ascii_digit())
}

impl Favorites {
    /// `invalidate` retires the shelf a change made wrong. `notice` shows a short result.
    pub fn new(
        host: Rc<dyn Host>,
        account: Rc<dyn Fn() -> Option<String>>,
        library: Option<Library>,
        invalidate: Rc<dyn Fn(Heart)>,
        notice: Rc<dyn Fn(&str)>,
    ) -> Self {
        let (state, changes) = Default::default();
        Self(Rc::new(Shell { host, account, library, invalidate, notice, state, changes }))
    }

    pub fn subscribe(&self, repaint: Rc<dyn Fn(&())>) -> Subscription {
        self.0.changes.add(repaint)
    }

    pub fn enabled(&self) -> bool {
        self.0.state.borrow().owner.is_some()
    }

    fn library(&self) -> Option<&Library> {
        self.0.library.as_ref().filter(|library| library.enabled())
    }

    fn current(&self) -> bool {
        let owner = self.0.state.borrow().owner.clone();
        owner.is_some() && owner == (self.0.account)()
    }

    fn membership(&self, key: &Key) -> Option<bool> {
        let state = self.0.state.borrow();
        if let Some(confirmed) = state.confirmed.get(key) {
            return Some(*confirmed);
        }
        if let Some(ids) = state.shelves.get(&key.0) {
            return Some(ids.contains(&key.1));
        }
        let known = state.known.as_ref()?;
        if known.present.contains(key) {
            return Some(true);
        }
        (known.complete || known.absent.contains(key)).then_some(false)
    }

    pub fn shown(&self, kind: Heart, id: &str) -> Shown {
        let key = (kind, id.to_owned());
        let selected = self.membership(&key);
        let state = self.0.state.borrow();
        let noun = kind.noun();
        Shown {
            visible: state.owner.is_some() && valid(id),
            disabled: state.reading.is_some() || state.pending.contains(&key),
            selected,
            label: match selected {
                Some(true) => tr_format!("取消收藏{noun}", "Remove {noun} from favorites"),
                Some(false) => tr_format!("收藏{noun}", "Add {noun} to favorites"),
                None if state.known.is_some() => {
                    tr_format!("{noun}收藏未核對", "Favorite status unverified for this {noun}")
                }
                None => tr_format!("重新確認{noun}收藏", "Check favorite status for this {noun} again"),
            },
        }
    }

    fn repaint(&self) {
        self.0.changes.call(&());
    }

    fn read(&self) {
        if !self.enabled() || self.0.state.borrow().reading.is_some() {
            return;
        }
        let handle = AbortHandle::new();
        let signal = handle.signal();
        self.0.state.borrow_mut().reading = Some(handle);
        self.repaint();
        let reply = self.0.host.request(Request::get("/tidal/favorites/ids", 8000, signal.clone()));
        let this = self.clone();
        let work = async move {
            let reply = reply.await;
            let mine = this.0.state.borrow().reading.as_ref().is_some_and(|r| r.signal().same(&signal));
            if !mine {
                return;
            }
            let foreign = reply.is_ok() && !this.current();
            let known = reply.ok().and_then(|reply| this.understand(&reply));
            let failed = known.is_none();
            {
                let mut state = this.0.state.borrow_mut();
                state.reading = None;
                if !foreign && !failed {
                    state.known = known;
                }
            }
            if failed && !foreign {
                (this.0.notice)(tr(
                    "暫時無法確認收藏，點愛心可重試",
                    "Could not verify favorites. Tap the heart to retry.",
                ));
            }
            this.repaint();
        };
        self.0.host.spawn(work.boxed_local());
    }

    fn understand(&self, reply: &Response) -> Option<Known> {
        let owner = self.0.state.borrow().owner.clone();
        let marked = reply.header("X-Tidal-Library-Account") == owner.as_deref();
        let data = reply.json().filter(|_| reply.ok() && marked)?;
        let mut present = HashSet::new();
        for (kind, field, required) in [
            (Heart::Track, "track_ids", true),
            (Heart::Album, "album_ids", true),
            (Heart::Artist, "artist_ids", false),
        ] {
            match data[field].as_array() {
                Some(ids) => present.extend(ids.iter().map(|id| (kind, id_text(id)))),
                None if required => return None,
                None => {}
            }
        }
        let absent = data["known_absent"].as_array().into_iter().flatten();
        let absent =
            absent.filter_map(|row| Some((Heart::read(&row["type"])?, id_text(&row["id"])))).collect();
        let complete = match &data["collection_complete"] {
            // An older host sends everything, unless it keeps a library of its own.
            Value::Null => self.library().is_none(),
            complete => *complete == true,
        };
        Some(Known { present, absent, complete })
    }

    /// Turn the heart around, once per tap and only from a known side.
    pub fn save(&self, kind: Heart, id: &str) {
        let key = (kind, id.to_owned());
        if !self.current() || !valid(id) || self.0.state.borrow().pending.contains(&key) {
            return;
        }
        let Some(selected) = self.membership(&key) else {
            if self.0.state.borrow().known.is_some() {
                (self.0.notice)(tr(
                    "尚未核對，請先進入「我的收藏」",
                    "Open My collection first to verify favorites.",
                ));
            } else {
                self.read();
            }
            return;
        };
        let favorite = !selected;
        let serial = {
            let mut state = self.0.state.borrow_mut();
            state.pending.insert(key.clone());
            state.serial
        };
        self.repaint();
        let this = self.clone();
        let work = async move {
            let saved = this.write(&key, favorite, serial).await;
            if this.0.state.borrow().serial != serial {
                return;
            }
            match (saved, favorite) {
                (Some(true), true) => (this.0.notice)(tr("已加入我的收藏", "Added to favorites")),
                (Some(true), false) => (this.0.notice)(tr("已取消收藏", "Removed from favorites")),
                (Some(false), _) => (this.0.notice)(tr(
                    "未能確認收藏變更，請下次進入收藏時核對",
                    "Could not confirm the change. Check next time you open your collection.",
                )),
                (None, _) => {}
            }
            this.0.state.borrow_mut().pending.remove(&key);
            this.repaint();
        };
        self.0.host.spawn(work.boxed_local());
    }

    /// Whether the host confirmed exactly this change. None if the login changed meanwhile.
    async fn write(&self, (kind, id): &Key, favorite: bool, serial: u64) -> Option<bool> {
        let change = json!({"type": kind.wire(), "id": id, "favorite": favorite});
        if let Some(library) = self.library() {
            return Some(library.edit(change).await.is_ok());
        }
        let owner = self.0.state.borrow().owner.clone();
        let mut payload = change;
        payload["account"] = json!(owner);
        let request =
            Request::post("/api/settings/tidal-favorite", payload.clone(), 15000, AbortSignal::default());
        let reply = self.0.host.request(request).await;
        if self.0.state.borrow().serial != serial || !self.current() {
            return None;
        }
        let data = reply.ok().filter(Response::ok).and_then(|reply| reply.json());
        let exact = |data: &Value| {
            data["ok"] == true
                && ["account", "type", "id", "favorite"].iter().all(|key| data[*key] == payload[*key])
        };
        if !data.as_ref().is_some_and(exact) {
            return Some(false);
        }
        self.acknowledge(*kind, id, favorite);
        (self.0.invalidate)(*kind);
        Some(true)
    }

    /// The host confirmed this change, here or through the personal library.
    pub fn acknowledge(&self, kind: Heart, id: &str, favorite: bool) {
        if self.current() {
            self.0.state.borrow_mut().confirmed.insert((kind, id.to_owned()), favorite);
            self.repaint();
        }
    }

    /// Only a complete, validated shelf proves both membership and absence for its kind.
    pub fn sync_shelf(&self, body: &Value) {
        let kind = match body["shelf"].as_str() {
            Some("tracks") => Heart::Track,
            Some("albums") => Heart::Album,
            Some("artists") => Heart::Artist,
            _ => return,
        };
        if body["shelf_complete"] != true || !self.current() {
            return;
        }
        let Some(rows) = body["collection"][format!("{}s", kind.wire())].as_array() else { return };
        let ids: HashSet<_> = rows.iter().map(|row| id_text(&row["id"])).collect();
        if ids.iter().any(|id| !valid(id)) {
            return;
        }
        {
            let mut state = self.0.state.borrow_mut();
            if state.owner.as_deref() != body["account"].as_str() {
                return;
            }
            state.confirmed.retain(|(item, _), _| *item != kind);
            state.shelves.insert(kind, ids);
        }
        self.repaint();
    }

    /// Take a complete collection of this account as the whole truth.
    pub fn sync(&self, account: &str, collection: &Value) {
        if self.0.state.borrow().owner.as_deref() != Some(account) {
            return;
        }
        let mut present = HashSet::new();
        for (kind, field) in [(Heart::Track, "tracks"), (Heart::Album, "albums"), (Heart::Artist, "artists")]
        {
            let rows = collection[field].as_array().into_iter().flatten();
            present.extend(rows.map(|row| (kind, id_text(&row["id"]))));
        }
        let reading = {
            let mut state = self.0.state.borrow_mut();
            state.confirmed.clear();
            state.shelves.clear();
            state.known = Some(Known { present, absent: HashSet::new(), complete: true });
            state.reading.take()
        };
        if let Some(reading) = reading {
            reading.abort();
        }
        self.repaint();
    }

    /// Follow the login. `force` reads again for the same account.
    pub fn observe(&self, enabled: bool, force: bool) {
        let next = (self.0.account)().filter(|_| enabled);
        if !force && next == self.0.state.borrow().owner {
            return;
        }
        let reading = {
            let mut state = self.0.state.borrow_mut();
            let serial = state.serial + 1;
            std::mem::replace(&mut *state, State { owner: next.clone(), serial, ..State::default() }).reading
        };
        if let Some(reading) = reading {
            reading.abort();
        }
        (self.0.notice)("");
        if next.is_some() {
            self.read();
        } else {
            self.repaint();
        }
    }
}
