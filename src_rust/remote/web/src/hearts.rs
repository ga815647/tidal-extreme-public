//! Heart buttons, wherever they appear, and the short notice of what they did.

use crate::dom::mount;
use crate::host::BrowserHost;
use leptos::prelude::*;
use remote_core::favorites::{Favorites, Heart, Shown};
use remote_core::io::{Host, Timer};
use remote_core::listen::Subscription;
use std::cell::RefCell;
use std::rc::Rc;
use web_sys::HtmlElement;

const SHAPE: &str = "M12 20.5 3.7 12a5.5 5.5 0 0 1 7.8-7.8l.5.5.5-.5a5.5 5.5 0 0 1 7.8 7.8Z";

/// One heart, kept up to date for as long as it is held.
pub struct HeartButton {
    favorites: Favorites,
    kind: Heart,
    id: Rc<RefCell<String>>,
    shown: RwSignal<Shown>,
    bound: RwSignal<String>,
    _repaint: Subscription,
}

impl HeartButton {
    pub fn new(favorites: &Favorites, kind: Heart, id: &str) -> Rc<Self> {
        let id = Rc::new(RefCell::new(id.to_owned()));
        let shown = RwSignal::new(favorites.shown(kind, &id.borrow()));
        let repaint = {
            let (favorites, id) = (favorites.clone(), id.clone());
            move |_: &()| {
                let next = favorites.shown(kind, &id.borrow());
                if shown.with_untracked(|now| *now != next) {
                    shown.set(next);
                }
            }
        };
        let bound = RwSignal::new(id.borrow().clone());
        let repaint = favorites.subscribe(Rc::new(repaint));
        Rc::new(Self { favorites: favorites.clone(), kind, id, shown, bound, _repaint: repaint })
    }

    /// Show another song's heart in the same place.
    pub fn bind(&self, id: &str) {
        if *self.id.borrow() != id {
            self.id.replace(id.to_owned());
            self.bound.set(id.to_owned());
            self.shown.set(self.favorites.shown(self.kind, id));
        }
    }

    pub fn view(self: &Rc<Self>, words: bool) -> impl IntoView + 'static {
        let (shown, bound) = (self.shown, self.bound);
        let label = move || shown.with(|s| s.label.clone());
        let this = self.clone();
        let save = move |event: web_sys::MouseEvent| {
            event.stop_propagation();
            let id = this.id.borrow().clone();
            this.favorites.save(this.kind, &id);
        };
        view! {
            <button type="button" data-favorite=self.kind.wire() data-id=move || bound.get()
                hidden=move || shown.with(|s| !s.visible) disabled=move || shown.with(|s| s.disabled)
                aria-pressed=move || shown.with(|s| s.selected.map(|on| on.to_string()))
                aria-label=label title=label on:click=save>
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d=SHAPE/></svg>
                {words.then(|| view! { <span>{label}</span> })}
            </button>
        }
    }
}

/// A line at the bottom of the page, gone after three seconds.
#[derive(Clone)]
pub struct Notice {
    host: Rc<BrowserHost>,
    text: RwSignal<String>,
    timer: Rc<RefCell<Option<Timer>>>,
    _shown: Rc<crate::dom::Mounted>,
}

impl Notice {
    pub fn new(host: Rc<BrowserHost>, root: &HtmlElement) -> Self {
        let text = RwSignal::new(String::new());
        let shown = mount(
            root,
            move || view! { <div class="favorite-result" role="status">{move || text.get()}</div> },
        );
        Self { host, text, timer: Rc::default(), _shown: Rc::new(shown) }
    }

    pub fn teller(&self) -> Rc<dyn Fn(&str)> {
        let (host, text, timer) = (self.host.clone(), self.text, self.timer.clone());
        Rc::new(move |message| {
            text.set(message.to_owned());
            let clear = move || text.set(String::new());
            let next = (!message.is_empty()).then(|| host.timer(3000, false, Rc::new(clear)));
            let last = timer.replace(next);
            drop(last);
        })
    }
}
