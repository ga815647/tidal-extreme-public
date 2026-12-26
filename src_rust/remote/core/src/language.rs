//! The remote picks one language before opening the page. Catalog data stays untouched.
use std::cell::Cell;

thread_local! {
    static ENGLISH: Cell<bool> = const { Cell::new(false) };
}

pub fn set_english(value: bool) {
    ENGLISH.set(value);
}

pub fn english() -> bool {
    ENGLISH.get()
}

pub fn tr(zh: &'static str, en: &'static str) -> &'static str {
    if english() {
        en
    } else {
        zh
    }
}

/// Both formats are checked by the compiler. Evaluate the arguments only once.
#[macro_export]
macro_rules! tr_format {
    ($zh:literal, $en:literal $(, $arg:expr)* $(,)?) => {
        if $crate::language::english() {
            format!($en $(, $arg)*)
        } else {
            format!($zh $(, $arg)*)
        }
    };
}
