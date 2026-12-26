//! JSON values with the number and string rules the host was written against.

use serde_json::Value;

/// Stands in for a UTF-16 surrogate without its pair. JavaScript keeps such text and
/// Rust strings cannot, so one bad title must not reject the reply that carries it.
/// U+FFFE is a noncharacter and never appears in real text.
pub const LONE_SURROGATE: char = '\u{FFFE}';

const MAX_SAFE_INTEGER: u64 = (1 << 53) - 1;

pub fn parse(text: &str) -> Result<Value, serde_json::Error> {
    serde_json::from_str(text)
        .or_else(|error| replace_lone_surrogates(text).map_or(Err(error), |s| serde_json::from_str(&s)))
}

/// Rewrite each `\uD800`-`\uDFFF` escape that has no partner. None if there is none.
fn replace_lone_surrogates(text: &str) -> Option<String> {
    let unit = |at: usize| {
        let hex = text.get(at..at + 6)?.strip_prefix("\\u")?;
        u16::from_str_radix(hex, 16).ok()
    };
    let mut fixed = String::new();
    let (mut from, mut at) = (0, 0);
    while let Some(found) = text[at..].find('\\') {
        at += found;
        at += match unit(at) {
            Some(0xD800..=0xDBFF) if matches!(unit(at + 6), Some(0xDC00..=0xDFFF)) => 12,
            Some(0xD800..=0xDFFF) => {
                fixed.push_str(&text[from..at]);
                fixed.push_str("\\uFFFE");
                from = at + 6;
                6
            }
            Some(_) => 6,
            // Any other escape is a backslash and one character.
            None => 1 + text[at + 1..].chars().next()?.len_utf8(),
        };
    }
    (from > 0).then(|| fixed + &text[from..])
}

/// `Number.isSafeInteger(v) && v >= 0`
pub fn safe_int(v: &Value) -> Option<u64> {
    let n = v.as_u64().or_else(|| {
        let n = v.as_f64()?;
        (n >= 0.0 && n.fract() == 0.0 && n <= MAX_SAFE_INTEGER as f64).then_some(n as u64)
    })?;
    (n <= MAX_SAFE_INTEGER).then_some(n)
}

/// `safe_int`, without zero.
pub fn positive(v: &Value) -> Option<u64> {
    safe_int(v).filter(|&n| n > 0)
}

/// A finite number that is not negative.
pub fn seconds(v: &Value) -> Option<f64> {
    v.as_f64().filter(|n| n.is_finite() && *n >= 0.0)
}

/// `String.prototype.trim`
pub fn trim(s: &str) -> &str {
    s.trim_matches(|c: char| c == '\u{feff}' || (c.is_whitespace() && c != '\u{85}'))
}

/// A string that is not blank, as sent.
pub fn text(v: &Value) -> Option<String> {
    v.as_str().filter(|s| !trim(s).is_empty()).map(str::to_owned)
}

pub fn id(v: &Value) -> Option<String> {
    safe_int(v).map(|n| n.to_string()).or_else(|| text(v))
}

pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64() != Some(0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(_) | Value::Object(_) => true,
    }
}
