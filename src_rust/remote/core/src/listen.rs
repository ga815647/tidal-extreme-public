//! Callbacks that may subscribe, unsubscribe or change state while they run.

use std::cell::{Cell, RefCell};
use std::rc::Rc;

type Entries<A> = RefCell<Vec<(u64, Rc<dyn Fn(&A)>)>>;

struct List<A> {
    next: Cell<u64>,
    entries: Entries<A>,
}

pub struct Listeners<A>(Rc<List<A>>);

/// Dropping it stops the calls.
pub struct Subscription(Option<Box<dyn FnOnce()>>);

impl<A> Default for Listeners<A> {
    fn default() -> Self {
        Self(Rc::new(List { next: Cell::new(0), entries: RefCell::default() }))
    }
}

impl<A: 'static> Listeners<A> {
    pub fn add(&self, listener: Rc<dyn Fn(&A)>) -> Subscription {
        let key = self.0.next.get();
        self.0.next.set(key + 1);
        self.0.entries.borrow_mut().push((key, listener));
        let list = Rc::downgrade(&self.0);
        Subscription(Some(Box::new(move || {
            let Some(list) = list.upgrade() else { return };
            let gone = {
                let mut entries = list.entries.borrow_mut();
                let at = entries.iter().position(|(live, _)| *live == key);
                at.map(|at| entries.remove(at))
            };
            // What a listener owns may reach this list again when it goes.
            drop(gone);
        })))
    }

    pub fn call(&self, value: &A) {
        let entries = self.0.entries.borrow().clone();
        for (key, listener) in entries {
            if self.0.entries.borrow().iter().any(|(live, _)| *live == key) {
                listener(value);
            }
        }
    }

    pub fn is_empty(&self) -> bool {
        self.0.entries.borrow().is_empty()
    }

    pub fn clear(&self) {
        let gone = self.0.entries.take();
        drop(gone);
    }
}

impl Drop for Subscription {
    fn drop(&mut self) {
        if let Some(stop) = self.0.take() {
            stop();
        }
    }
}
