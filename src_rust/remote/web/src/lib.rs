//! The phone remote's pages, compiled to WebAssembly.

mod advanced;
mod app;
mod artwork;
mod browse;
mod collection;
mod dom;
mod fold;
mod hearts;
mod host;
#[cfg(feature = "collection")]
mod library_panel;
mod lyrics;
mod player;
mod queue;
mod rows;
mod settings;
mod warning;

use std::cell::RefCell;
use std::rc::Rc;
use wasm_bindgen::prelude::*;
use wasm_bindgen::JsCast;
use web_sys::{HtmlElement, PageTransitionEvent};

thread_local! {
    static RUNNING: RefCell<Option<Rc<app::App>>> = const { RefCell::new(None) };
}

fn open() {
    let Some(root) = leptos::prelude::document().get_element_by_id("remote") else { return };
    let app = app::App::start(root.unchecked_into::<HtmlElement>());
    RUNNING.replace(Some(app));
}

#[wasm_bindgen(start)]
pub fn start() {
    let lang = leptos::prelude::document().document_element().and_then(|el| el.get_attribute("lang"));
    remote_core::language::set_english(lang.as_deref() == Some("en"));
    dom::stop_after_panic(host::cut_off);
    open();
    let window = leptos::prelude::window();
    // These two outlive every page, so a page kept by the browser can come back.
    std::mem::forget(dom::listen(&window, "pagehide", |_| {
        let app = RUNNING.take();
        if let Some(app) = app {
            app.dispose();
        }
    }));
    std::mem::forget(dom::listen(&window, "pageshow", |event| {
        if event.dyn_ref::<PageTransitionEvent>().is_some_and(PageTransitionEvent::persisted) {
            open();
        }
    }));
}
