//! The browser as the surroundings of the remote's logic.

use crate::dom::{crashed, listen};
use futures::future::{pending, ready, FutureExt, LocalBoxFuture};
use js_sys::Array;
use leptos::prelude::*;
use remote_core::catalog::is_same_origin_path;
use remote_core::io::{
    AbortHandle, Body, Host, Method, Reply, Request, RequestError, Response, Stream, StreamEvent, Timer,
};
use std::cell::{Cell, RefCell};
use std::rc::Rc;
use wasm_bindgen::prelude::*;
use wasm_bindgen::JsCast;
use wasm_bindgen_futures::{spawn_local, JsFuture};
use web_sys::{AbortController, AbortSignal, DomException, EventSource, Headers, MessageEvent, RequestInit};

pub struct BrowserHost {
    /// Aborted when the page goes, together with everything it still waits for.
    life: RefCell<Rc<AbortHandle>>,
}

thread_local! {
    /// Aborts every request of this page, whatever state the program is in.
    static PAGE: Option<AbortController> = AbortController::new().ok();
    static STREAMS: RefCell<Vec<EventSource>> = const { RefCell::new(Vec::new()) };
}

/// End all contact with the player after a crash. Uses nothing the crash may have broken.
pub fn cut_off() {
    PAGE.with(|page| page.iter().for_each(AbortController::abort));
    STREAMS.with(|streams| {
        if let Ok(streams) = streams.try_borrow() {
            streams.iter().for_each(EventSource::close);
        }
    });
}

#[wasm_bindgen]
extern "C" {
    // Timer ids are kept as given. They are numbers, but need not fit in 32 bits.
    #[wasm_bindgen(js_name = setTimeout)]
    fn set_timeout(run: &js_sys::Function, ms: f64) -> JsValue;
    #[wasm_bindgen(js_name = setInterval)]
    fn set_interval(run: &js_sys::Function, ms: f64) -> JsValue;
    #[wasm_bindgen(js_name = clearTimeout)]
    fn clear_timeout(id: &JsValue);
    #[wasm_bindgen(js_name = clearInterval)]
    fn clear_interval(id: &JsValue);
}

struct Running {
    id: JsValue,
    repeat: bool,
    live: Rc<Cell<bool>>,
}

impl Drop for Running {
    fn drop(&mut self) {
        self.live.set(false);
        if self.repeat {
            clear_interval(&self.id);
        } else {
            clear_timeout(&self.id);
        }
    }
}

struct OpenStream {
    source: EventSource,
    _listeners: [crate::dom::Listener; 2],
}

impl Drop for OpenStream {
    fn drop(&mut self) {
        self.source.close();
        STREAMS.with_borrow_mut(|streams| streams.retain(|other| *other != self.source));
    }
}

fn failure(error: &JsValue) -> RequestError {
    match error.dyn_ref::<DomException>().map(DomException::name).as_deref() {
        Some("AbortError") => RequestError::Aborted,
        Some("TimeoutError") => RequestError::Timeout,
        _ => RequestError::Failed,
    }
}

async fn receive(promise: js_sys::Promise, account: Option<&str>) -> Result<Response, JsValue> {
    let response: web_sys::Response = JsFuture::from(promise).await?.dyn_into()?;
    let mut headers = Vec::new();
    for entry in js_sys::try_iter(&response.headers())?.into_iter().flatten() {
        let pair: Array = entry?.unchecked_into();
        if let (Some(key), Some(value)) = (pair.get(0).as_string(), pair.get(1).as_string()) {
            headers.push((key, value));
        }
    }
    let mut reply = Response { status: response.status(), headers, text: String::new() };
    // The cache still checks that this request owns its slot before reacting to the headers.
    if !account.is_some_and(|owner| reply.invalidates_catalog(owner)) {
        reply.text = JsFuture::from(response.text()?).await?.as_string().unwrap_or_default();
    }
    Ok(reply)
}

impl BrowserHost {
    pub fn new() -> Rc<Self> {
        Rc::new(Self { life: RefCell::default() })
    }

    pub fn dispose(&self) {
        let life = self.life.borrow().clone();
        life.abort();
    }

    fn send(&self, request: &Request, controller: &AbortController) -> Result<js_sys::Promise, JsValue> {
        let options = RequestInit::new();
        let headers = Headers::new()?;
        for (key, value) in &request.headers {
            headers.append(key, value)?;
        }
        match &request.body {
            Body::Empty => {}
            Body::Json(body) => {
                headers.set("Content-Type", "application/json")?;
                options.set_body(&body.to_string().into());
            }
            Body::File(file) => {
                let file = file.downcast_ref::<web_sys::File>().ok_or(JsValue::NULL)?;
                options.set_body(file);
            }
        }
        options.set_method(if request.method == Method::Post { "POST" } else { "GET" });
        options.set_headers(&headers);
        options.set_mode(web_sys::RequestMode::SameOrigin);
        options.set_credentials(web_sys::RequestCredentials::SameOrigin);
        options.set_cache(web_sys::RequestCache::NoStore);
        options.set_redirect(web_sys::RequestRedirect::Error);
        let deadline = AbortSignal::timeout_with_u32(request.timeout_ms);
        let page = PAGE.with(|page| page.as_ref().map(AbortController::signal)).ok_or(JsValue::NULL)?;
        options.set_signal(Some(&AbortSignal::any(&Array::of3(&controller.signal(), &deadline, &page))));
        Ok(window().fetch_with_str_and_init(&request.url, &options))
    }
}

impl Host for BrowserHost {
    fn now(&self) -> f64 {
        window().performance().map_or_else(js_sys::Date::now, |clock| clock.now())
    }

    fn wall_clock(&self) -> f64 {
        js_sys::Date::now()
    }

    fn hidden(&self) -> bool {
        document().hidden()
    }

    fn request(&self, request: Request) -> LocalBoxFuture<'static, Reply> {
        if crashed() {
            // A reply that was already here may still wake its task. It gets no further.
            return pending().boxed_local();
        }
        let life = self.life.borrow().signal();
        if life.aborted() || request.abort.aborted() {
            return ready(Err(RequestError::Aborted)).boxed_local();
        }
        let controller = match AbortController::new() {
            Ok(controller) if is_same_origin_path(&request.url) => controller,
            _ => return ready(Err(RequestError::Failed)).boxed_local(),
        };
        let sent = match self.send(&request, &controller) {
            Ok(sent) => sent,
            Err(error) => return ready(Err(failure(&error))).boxed_local(),
        };
        let cancel = |signal: &remote_core::io::AbortSignal| {
            let controller = controller.clone();
            signal.on_abort(move || controller.abort())
        };
        let watches = [cancel(&life), cancel(&request.abort)];
        async move {
            let _watches = watches;
            receive(sent, request.catalog_account.as_deref()).await.map_err(|error| failure(&error))
        }
        .boxed_local()
    }

    fn timer(&self, ms: u32, repeat: bool, run: Rc<dyn Fn()>) -> Timer {
        let live = Rc::new(Cell::new(true));
        let on = live.clone();
        let run = Closure::<dyn Fn()>::new(move || {
            if on.get() && !crashed() {
                run();
            }
        });
        // The browser frees the callback once it cannot call it any more. A cancelled
        // timer may still fire late, and must then do nothing rather than fail.
        let run = run.into_js_value();
        let (callback, ms) = (run.unchecked_ref(), f64::from(ms.min(i32::MAX as u32)));
        let id = if repeat { set_interval(callback, ms) } else { set_timeout(callback, ms) };
        Box::new(Running { id, repeat, live })
    }

    fn spawn(&self, work: LocalBoxFuture<'static, ()>) {
        spawn_local(work);
    }

    fn open_events(&self, url: &str, on_event: Rc<dyn Fn(StreamEvent)>) -> Option<Stream> {
        if crashed() {
            return None;
        }
        let source = EventSource::new(url).ok()?;
        STREAMS.with_borrow_mut(|streams| streams.push(source.clone()));
        let on_error = on_event.clone();
        let listeners = [
            listen(&source, "cursor", move |event| {
                let data = event.dyn_ref::<MessageEvent>().and_then(|event| event.data().as_string());
                if let Some(data) = data {
                    on_event(StreamEvent::Cursor(data));
                }
            }),
            listen(&source, "error", move |_| on_error(StreamEvent::Error)),
        ];
        Some(Box::new(OpenStream { source, _listeners: listeners }))
    }
}
