//! Text as the listener would type it: no case, no accents on Latin letters.

use js_sys::{JsString, RegExp};

thread_local! {
    static ACCENTS: RegExp = RegExp::new(r"(\p{Script=Latin})\p{M}+", "gu");
    static BLANKS: RegExp = RegExp::new(r"\s+", "g");
}

pub fn fold(text: &str) -> String {
    let plain = JsString::from(text).normalize("NFKD").to_lower_case();
    let plain = ACCENTS.with(|accents| plain.replace_by_pattern(accents, "$1")).normalize("NFC");
    BLANKS.with(|blanks| plain.replace_by_pattern(blanks, " ")).trim().into()
}
