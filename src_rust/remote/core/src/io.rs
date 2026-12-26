//! What the remote needs from its surroundings. A browser or a test provides it.

use crate::json::parse;
use futures::channel::oneshot;
use futures::future::{select, Either, LocalBoxFuture};
use serde_json::Value;
use std::any::Any;
use std::cell::{Cell, RefCell};
use std::future::Future;
use std::pin::pin;
use std::rc::Rc;

type Callback = Box<dyn FnOnce()>;

#[derive(Default)]
struct Shared {
    aborted: Cell<bool>,
    next: Cell<u64>,
    waiting: RefCell<Vec<(u64, Callback)>>,
}

/// Cancels the work holding its signal.
#[derive(Default)]
pub struct AbortHandle {
    shared: Rc<Shared>,
    /// Keeps the link to a parent signal for as long as this handle lives.
    _parent: Option<AbortWatch>,
}

#[derive(Clone, Default)]
pub struct AbortSignal(Rc<Shared>);

/// Runs its callback on abort. Dropping it first forgets the callback.
pub struct AbortWatch(Rc<Shared>, u64);

impl AbortHandle {
    pub fn new() -> Self {
        Self::default()
    }

    /// A handle that is also aborted together with `parent`.
    pub fn child(parent: &AbortSignal) -> Self {
        let shared = Rc::new(Shared::default());
        let linked = shared.clone();
        Self { _parent: Some(parent.on_abort(move || abort(&linked))), shared }
    }

    pub fn signal(&self) -> AbortSignal {
        AbortSignal(self.shared.clone())
    }

    pub fn abort(&self) {
        abort(&self.shared);
    }
}

fn abort(shared: &Shared) {
    if !shared.aborted.replace(true) {
        let waiting = shared.waiting.take();
        for (_, callback) in waiting {
            callback();
        }
    }
}

impl AbortSignal {
    pub fn aborted(&self) -> bool {
        self.0.aborted.get()
    }

    /// Runs at once if the signal is already aborted.
    pub fn on_abort(&self, callback: impl FnOnce() + 'static) -> AbortWatch {
        let key = self.0.next.get();
        self.0.next.set(key + 1);
        if self.aborted() {
            callback();
        } else {
            self.0.waiting.borrow_mut().push((key, Box::new(callback)));
        }
        AbortWatch(self.0.clone(), key)
    }

    /// Wait for `work`, or None as soon as this signal is aborted.
    pub async fn guard<T>(&self, work: impl Future<Output = T>) -> Option<T> {
        let (stop, stopped) = oneshot::channel::<()>();
        let _watch = self.on_abort(move || {
            let _ = stop.send(());
        });
        match select(stopped, pin!(work)).await {
            Either::Left(_) => None,
            Either::Right((value, _)) => Some(value),
        }
    }

    pub fn same(&self, other: &Self) -> bool {
        Rc::ptr_eq(&self.0, &other.0)
    }
}

impl Drop for AbortWatch {
    fn drop(&mut self) {
        // The callback may own values whose own drop reaches this signal again.
        let forgotten = {
            let mut waiting = self.0.waiting.borrow_mut();
            let at = waiting.iter().position(|(key, _)| *key == self.1);
            at.map(|at| waiting.swap_remove(at))
        };
        drop(forgotten);
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Method {
    Get,
    Post,
}

#[derive(Clone)]
pub enum Body {
    Empty,
    Json(Value),
    /// A file the listener chose. Only the host can read it.
    File(Rc<dyn Any>),
}

pub struct Request {
    /// For catalog reads only. Account changes invalidate cached data even if the body fails.
    pub catalog_account: Option<String>,
    pub method: Method,
    /// Always a path on the player that served the page.
    pub url: String,
    pub headers: Vec<(&'static str, String)>,
    pub body: Body,
    pub timeout_ms: u32,
    pub abort: AbortSignal,
}

impl Request {
    pub fn get(url: impl Into<String>, timeout_ms: u32, abort: AbortSignal) -> Self {
        Self {
            catalog_account: None,
            method: Method::Get,
            url: url.into(),
            headers: Vec::new(),
            body: Body::Empty,
            timeout_ms,
            abort,
        }
    }

    pub fn post(url: impl Into<String>, body: Value, timeout_ms: u32, abort: AbortSignal) -> Self {
        Self { method: Method::Post, body: Body::Json(body), ..Self::get(url, timeout_ms, abort) }
    }
}

#[derive(Clone, Debug)]
pub struct Response {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub text: String,
}

impl Response {
    pub fn invalidates_catalog(&self, account: &str) -> bool {
        matches!(self.status, 401 | 409)
            || self.header("X-Tidal-Library-Account").is_some_and(|marker| marker != account)
    }

    pub fn ok(&self) -> bool {
        (200..300).contains(&self.status)
    }

    pub fn header(&self, name: &str) -> Option<&str> {
        let found = self.headers.iter().find(|(key, _)| key.eq_ignore_ascii_case(name));
        found.map(|(_, value)| value.as_str())
    }

    pub fn json(&self) -> Option<Value> {
        parse(&self.text).ok()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RequestError {
    Aborted,
    Timeout,
    Failed,
}

pub type Reply = Result<Response, RequestError>;

pub enum StreamEvent {
    Cursor(String),
    Error,
}

/// An open event stream. Dropping it closes the connection.
pub type Stream = Box<dyn Any>;
/// A running timer. Dropping it cancels the timer.
pub type Timer = Box<dyn Any>;

pub trait Host {
    /// Milliseconds on a clock that never goes back.
    fn now(&self) -> f64;
    /// Milliseconds since 1970. Keeps running while the phone sleeps.
    fn wall_clock(&self) -> f64;
    /// Whether the page is in the background.
    fn hidden(&self) -> bool;
    /// Send at once. The future only waits for the reply.
    fn request(&self, request: Request) -> LocalBoxFuture<'static, Reply>;
    /// Call `run` after `ms`, or every `ms`.
    fn timer(&self, ms: u32, repeat: bool, run: Rc<dyn Fn()>) -> Timer;
    fn spawn(&self, work: LocalBoxFuture<'static, ()>);
    /// None if the platform has no event streams. Events arrive after this returns.
    fn open_events(&self, url: &str, on_event: Rc<dyn Fn(StreamEvent)>) -> Option<Stream>;
}
