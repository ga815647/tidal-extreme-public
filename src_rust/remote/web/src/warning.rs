//! The volume warning. Nothing can be played before the listener has seen it.

use crate::dom::{find, listen, local_storage, save_local, try_find, Listener};
use crate::host::BrowserHost;
use leptos::prelude::*;
use remote_core::io::{Host, Timer};
use remote_core::language::tr;
use remote_core::tr_format;
use std::cell::RefCell;
use std::rc::Rc;
use web_sys::{HtmlButtonElement, HtmlDialogElement, HtmlElement, HtmlInputElement};

const KEY: &str = "srovaVolumeSafetyWarningDismissedV1";
const SECONDS: f64 = 10.0;

/// Dropping it closes the warning without unlocking the page.
pub struct Warning {
    dialog: HtmlDialogElement,
    _click: Listener,
    _timer: Rc<RefCell<Option<Timer>>>,
}

impl Drop for Warning {
    fn drop(&mut self) {
        self.dialog.close();
    }
}

/// Lock `root` until the listener confirms, unless they asked not to be told again.
pub fn show(host: &Rc<BrowserHost>, root: &HtmlElement) -> Option<Warning> {
    let known = local_storage(KEY).as_deref() == Some("1");
    root.set_inert(!known);
    if known {
        return None;
    }
    let dialog: HtmlDialogElement = find(document().body()?.as_ref(), "#srovaVolumeSafetyModal");
    let button: HtmlButtonElement = find(&dialog, "button");
    let remember: HtmlInputElement = find(&dialog, "input");
    remember.set_checked(false);
    button.set_disabled(true);
    let _ = dialog.show_modal();
    let until = host.now() + SECONDS * 1000.0;
    let timer: Rc<RefCell<Option<Timer>>> = Rc::default();
    let tick = {
        let (host, button, timer) = (host.clone(), button.clone(), Rc::downgrade(&timer));
        move || {
            let left = ((until - host.now()) / 1000.0).ceil();
            button.set_disabled(left > 0.0);
            if left > 0.0 {
                button.set_text_content(Some(&tr_format!(
                    "請先閱讀警示（{left} 秒）",
                    "Read the warning first ({left} s)"
                )));
            } else {
                button.set_text_content(Some(tr("我了解", "I understand")));
                if let Some(timer) = timer.upgrade() {
                    drop(timer.take());
                }
            }
        }
    };
    tick();
    timer.replace(Some(host.timer(250, true, Rc::new(tick))));
    let click = {
        let (host, dialog, button, root) = (host.clone(), dialog.clone(), button.clone(), root.clone());
        move |_| {
            if button.disabled() || host.now() < until {
                return;
            }
            if remember.checked() {
                save_local(KEY, "1");
            }
            dialog.close();
            root.set_inert(false);
            if let Some(first) = try_find::<HtmlElement>(&root, "button:enabled") {
                let _ = first.focus();
            }
        }
    };
    Some(Warning { _click: listen(&button, "click", click), dialog, _timer: timer })
}
