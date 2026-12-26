//! The few things the pages do to the document directly.

use js_sys::{Array, Function, Object, Reflect};
use leptos::mount::mount_to;
use leptos::prelude::*;
use std::any::Any;
use std::cell::{Cell, RefCell};
use wasm_bindgen::prelude::*;
use wasm_bindgen::JsCast;
use web_sys::{AddEventListenerOptions, Element, Event, EventTarget, FocusOptions, HtmlElement};

thread_local! {
    static CRASHED: Cell<bool> = const { Cell::new(false) };
}

/// After a panic no callback may touch the program's state again, and nothing may be sent.
pub fn stop_after_panic(cut_off: fn()) {
    std::panic::set_hook(Box::new(move |info| {
        CRASHED.set(true);
        cut_off();
        web_sys::console::error_1(&info.to_string().into());
    }));
}

pub fn crashed() -> bool {
    CRASHED.get()
}

/// A view on the page. Dropping it removes the view.
pub type Mounted = Box<dyn Any>;

/// Add a view to the end of `parent` at once, so it can be measured or focused next.
pub fn mount<N: IntoView + 'static>(parent: &Element, view: impl FnOnce() -> N + 'static) -> Mounted
where
    N::State: 'static,
{
    // A handler runs on behalf of the view it is in. What it opens must outlive that view.
    let owner = root();
    let parent = parent.clone().unchecked_into::<HtmlElement>();
    let shown = owner.with(|| mount_to(parent, view));
    Box::new((shown, owner))
}

/// An owner of its own. Making one also makes it the current owner, and signals made
/// later by plain listeners would then end with a view they are not part of.
pub fn root() -> Owner {
    let last = Owner::current();
    let owner = Owner::new_root(None);
    match last {
        Some(last) => last.set(),
        None => owner.clone().unset(),
    }
    owner
}

/// The options of a select that follow another choice. They are new elements each time:
/// changed in place, the browser would keep the old position selected.
pub fn options<N: IntoView + 'static>(
    choice: RwSignal<String>,
    list: impl Fn(String) -> N + Clone + Send + Sync + 'static,
) -> impl IntoView {
    view! { <For each=move || [choice.get()] key=String::clone children=list/> }
}

/// A place that shows one view at a time.
pub struct Slot {
    pub parent: HtmlElement,
    shown: RefCell<Option<Mounted>>,
}

impl Slot {
    pub fn new(parent: HtmlElement) -> Self {
        Self { parent, shown: RefCell::default() }
    }

    pub fn clear(&self) {
        let gone = self.shown.take();
        drop(gone);
    }

    pub fn show<N: IntoView + 'static>(&self, view: impl FnOnce() -> N + 'static)
    where
        N::State: 'static,
    {
        self.clear();
        let shown = mount(&self.parent, view);
        self.shown.replace(Some(shown));
    }
}

/// Text the page changes at once, before it measures or scrolls anything.
#[derive(Default)]
pub struct Line {
    text: RefCell<String>,
    place: RefCell<Option<HtmlElement>>,
}

impl Line {
    pub fn new(text: &str) -> Self {
        Self { text: RefCell::new(text.to_owned()), place: RefCell::default() }
    }

    /// Show the text in `place` from now on.
    pub fn bind(&self, place: Option<HtmlElement>) {
        self.place.replace(place);
        self.write();
    }

    pub fn set(&self, text: impl Into<String>) {
        self.text.replace(text.into());
        self.write();
    }

    pub fn get(&self) -> String {
        self.text.borrow().clone()
    }

    fn write(&self) {
        let (text, place) = (self.text.borrow(), self.place.borrow());
        if let Some(place) = place.as_ref().filter(|p| p.text_content().as_deref() != Some(&*text)) {
            place.set_text_content(Some(&text));
        }
    }

    pub fn attribute(&self, name: &str, value: &str) {
        if let Some(place) = &*self.place.borrow() {
            let _ = place.set_attribute(name, value);
        }
    }
}

pub fn try_find<T: JsCast>(root: &Element, css: &str) -> Option<T> {
    root.query_selector(css).ok().flatten()?.dyn_into().ok()
}

/// An element the program itself put on the page.
pub fn find<T: JsCast>(root: &Element, css: &str) -> T {
    try_find(root, css).unwrap_or_else(|| panic!("missing {css}"))
}

pub fn find_all(root: &Element, css: &str) -> Vec<HtmlElement> {
    let Ok(nodes) = root.query_selector_all(css) else { return Vec::new() };
    (0..nodes.length()).filter_map(|i| nodes.get(i)?.dyn_into().ok()).collect()
}

/// The element of type `T` an event came from, or its nearest ancestor matching `css`.
pub fn closest<T: JsCast>(event: &Event, css: &str) -> Option<T> {
    event.target()?.dyn_into::<Element>().ok()?.closest(css).ok().flatten()?.dyn_into().ok()
}

/// Where on the page a pointer is. A touch reports fractions, which web-sys cuts off.
pub fn point(event: &Event) -> (f64, f64) {
    let read = |key: &str| Reflect::get(event, &key.into()).ok().and_then(|n| n.as_f64()).unwrap_or(0.0);
    (read("clientX"), read("clientY"))
}

pub fn active_element() -> Option<HtmlElement> {
    document().active_element()?.dyn_into().ok()
}

pub fn is_active(el: &Element) -> bool {
    document().active_element().as_ref() == Some(el)
}

/// Focus without moving the page.
pub fn focus(el: &HtmlElement) {
    let options = FocusOptions::new();
    options.set_prevent_scroll(true);
    let _ = el.focus_with_options(&options);
}

pub fn scroll_nearest(el: &Element) {
    let options = web_sys::ScrollIntoViewOptions::new();
    options.set_block(web_sys::ScrollLogicalPosition::Nearest);
    el.scroll_into_view_with_scroll_into_view_options(&options);
}

/// Listens until dropped.
pub struct Listener {
    target: EventTarget,
    kind: &'static str,
    run: Closure<dyn Fn(Event)>,
}

pub fn listen(target: &EventTarget, kind: &'static str, run: impl Fn(Event) + 'static) -> Listener {
    let run = Closure::<dyn Fn(Event)>::new(move |event| {
        if !crashed() {
            run(event);
        }
    });
    let options = AddEventListenerOptions::new();
    // Scrolling never waits for the page. Nothing here prevents it.
    options.set_passive(matches!(kind, "wheel" | "touchmove"));
    let _ = target.add_event_listener_with_callback_and_add_event_listener_options(
        kind,
        run.as_ref().unchecked_ref(),
        &options,
    );
    Listener { target: target.clone(), kind, run }
}

impl Drop for Listener {
    fn drop(&mut self) {
        let _ = self.target.remove_event_listener_with_callback(self.kind, self.run.as_ref().unchecked_ref());
    }
}

pub fn prefers_reduced_motion() -> bool {
    let query = window().match_media("(prefers-reduced-motion: reduce)");
    query.ok().flatten().is_some_and(|query| query.matches())
}

/// A running animation, if the browser has them.
pub struct Motion(Option<JsValue>);

impl Motion {
    pub fn cancel(&self) {
        let Some(animation) = &self.0 else { return };
        let cancel =
            Reflect::get(animation, &"cancel".into()).ok().and_then(|f| f.dyn_into::<Function>().ok());
        if let Some(cancel) = cancel {
            let _ = cancel.call0(animation);
        }
    }
}

/// Bring an arriving view in from `offset`. The page underneath is already usable.
pub fn enter(el: &Element, offset: &str, opacity: f64, ms: f64) -> Motion {
    let frame = |transform: &str, opacity: f64| {
        let frame = Object::new();
        for (key, value) in [
            ("transform", JsValue::from_str(transform)),
            ("opacity", opacity.into()),
            ("easing", "cubic-bezier(.2,.75,.25,1)".into()),
        ] {
            let _ = Reflect::set(&frame, &key.into(), &value);
        }
        frame
    };
    let frames = Array::of2(&frame(offset, opacity), &frame("none", 1.0));
    let animate = Reflect::get(el, &"animate".into()).ok().and_then(|f| f.dyn_into::<Function>().ok());
    Motion(animate.and_then(|animate| animate.call2(el, &frames, &ms.into()).ok()))
}

pub fn local_storage(key: &str) -> Option<String> {
    window().local_storage().ok().flatten()?.get_item(key).ok().flatten()
}

/// Storage can be turned off. The page then remembers nothing, and works the same.
pub fn save_local(key: &str, value: &str) {
    if let Ok(Some(storage)) = window().local_storage() {
        let _ = storage.set_item(key, value);
    }
}
