//! Covers. A page shows only pictures from places it trusts.

use crate::dom::{listen, Listener};
use leptos::prelude::*;
use std::cell::RefCell;
use std::rc::Rc;
use wasm_bindgen::JsCast;
use web_sys::{HtmlCanvasElement, HtmlElement, HtmlImageElement};

/// Pictures in lists come from TIDAL or from the player itself.
pub fn trusted(url: &str) -> bool {
    let tidal = ["https://resources.tidal.com/", "https://images.tidal.com/"];
    let word = |c: u8| c.is_ascii_alphanumeric() || matches!(c, b'_' | b'.' | b'/' | b'-');
    let own = url.strip_prefix("/ui_web/").is_some_and(|path| !path.is_empty() && path.bytes().all(word));
    tidal.iter().any(|origin| url.starts_with(origin)) || (own && !url.contains(".."))
}

/// A small frame that stays empty if the picture does not load. A trusted `fallback` is
/// tried once.
pub fn art(url: &str, fallback: Option<&str>) -> impl IntoView {
    let source = RwSignal::new(Some(url.to_owned()).filter(|url| trusted(url)));
    let loaded = RwSignal::new(false);
    let fallback = RwSignal::new(fallback.filter(|other| *other != url && trusted(other)).map(str::to_owned));
    let failed = move |_| source.set(fallback.write_untracked().take());
    view! {
        <span class="b-art" class:has-art=move || loaded.get()>
            {move || source.get().is_some().then(|| view! {
                <img alt="" loading="lazy" referrerpolicy="no-referrer" src=move || source.get()
                    on:load=move |_| loaded.set(true) on:error=failed/>
            })}
        </span>
    }
}

/// The playing cover, its thumbnail and the tint behind the player, from one download.
pub struct Cover {
    frame: HtmlElement,
    thumb: HtmlElement,
    ambient: HtmlElement,
    shown: RefCell<Option<(HtmlImageElement, Listener)>>,
    url: RefCell<Option<String>>,
}

impl Cover {
    pub fn new(frame: HtmlElement, thumb: HtmlElement, ambient: HtmlElement) -> Rc<Self> {
        Rc::new(Self { frame, thumb, ambient, shown: RefCell::default(), url: RefCell::default() })
    }

    pub fn show(self: &Rc<Self>, url: Option<&str>) {
        if self.url.borrow().as_deref() == url {
            return;
        }
        self.url.replace(url.map(str::to_owned));
        let old = self.shown.take();
        drop(old);
        for place in [&self.frame, &self.thumb] {
            for image in crate::dom::find_all(place, "img") {
                image.remove();
            }
        }
        self.ambient.set_text_content(None);
        let lower = url.unwrap_or_default().to_ascii_lowercase();
        let known = lower.starts_with("http://") || lower.starts_with("https://");
        let own = lower.starts_with('/') && !lower.starts_with("//");
        let Some(url) = url.filter(|_| known || own) else { return };
        let Ok(image) = HtmlImageElement::new() else { return };
        image.set_referrer_policy("no-referrer");
        image.set_alt("");
        image.set_hidden(true);
        let loaded = {
            let (this, image) = (Rc::downgrade(self), image.clone());
            move |_| {
                if let Some(this) = this.upgrade().filter(|_| image.is_connected()) {
                    image.set_hidden(false);
                    this.spread(&image);
                }
            }
        };
        let listener = listen(&image, "load", loaded);
        let _ = self.frame.append_child(&image);
        image.set_src(url);
        self.shown.replace(Some((image, listener)));
    }

    /// Paint from the picture already decoded. It can be drawn from another origin, but
    /// the page cannot read its pixels back.
    fn spread(&self, image: &HtmlImageElement) {
        if let Ok(copy) = image.clone_node() {
            let _ = self.thumb.append_child(&copy);
        }
        let Ok(canvas) = document().create_element("canvas") else { return };
        let canvas: HtmlCanvasElement = canvas.unchecked_into();
        canvas.set_width(8);
        canvas.set_height(8);
        let context = canvas.get_context("2d").ok().flatten();
        let Some(context) = context.and_then(|c| c.dyn_into::<web_sys::CanvasRenderingContext2d>().ok())
        else {
            return;
        };
        let _ = js_sys::Reflect::set(&context, &"imageSmoothingQuality".into(), &"high".into());
        let _ = context.draw_image_with_html_image_element_and_dw_and_dh(image, 0.0, 0.0, 8.0, 8.0);
        let _ = self.ambient.append_child(&canvas);
    }
}
