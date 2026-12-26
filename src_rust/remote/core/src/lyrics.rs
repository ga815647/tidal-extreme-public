//! Lyrics for the audible track, timed by the playback clock.

use crate::json::{text, trim};
use crate::language::tr;
use crate::tr_format;
use serde_json::Value;

const DEFAULT_ADVANCE: i32 = 200;
pub const MAX_ADVANCE: i32 = 3000;

#[derive(Clone, Debug, PartialEq)]
pub enum Lyrics {
    Missing,
    Plain(String),
    /// Start in milliseconds and words, in order.
    Synced(Vec<(f64, String)>),
}

/// None if the reply cannot be understood.
pub fn parse(data: &Value) -> Option<Lyrics> {
    if data["error"] == "no_lyrics" {
        return Some(Lyrics::Missing);
    }
    if data["synced"] == false {
        if let Some(words) = text(&data["text"]) {
            return Some(Lyrics::Plain(words));
        }
    }
    let lines = data["lines"].as_array().filter(|_| data["synced"] == true)?;
    let timed = |line: &Value| {
        let ms = line["ms"].as_f64().filter(|ms| *ms >= 0.0)?;
        Some((ms, line["text"].as_str().filter(|words| !trim(words).is_empty())?.to_owned()))
    };
    let mut lines: Vec<_> = lines.iter().filter_map(timed).collect();
    lines.sort_by(|a, b| a.0.total_cmp(&b.0));
    Some(if lines.is_empty() { Lyrics::Missing } else { Lyrics::Synced(lines) })
}

/// The line sung at `ms`, and how long until the next one begins.
pub fn follow(stamps: &[f64], ms: f64) -> (Option<usize>, u32) {
    let next = stamps.partition_point(|&stamp| stamp <= ms);
    let delay = stamps.get(next).map_or(250.0, |stamp| (stamp - ms).ceil().max(1.0));
    (next.checked_sub(1), delay.min(f64::from(i32::MAX)) as u32)
}

/// How early lines are shown, as the listener last set it.
pub fn saved_advance(saved: Option<&str>) -> i32 {
    let value = saved.and_then(|s| s.parse().ok());
    value.filter(|ms: &i32| ms.abs() <= MAX_ADVANCE && ms % 100 == 0).unwrap_or(DEFAULT_ADVANCE)
}

pub fn advance_label(ms: i32) -> String {
    let seconds = f64::from(ms.abs()) / 1000.0;
    match ms {
        0 => tr("原始時間", "Original timing").into(),
        1.. => tr_format!("提前 {seconds:.1} 秒", "{seconds:.1} s earlier"),
        _ => tr_format!("延後 {seconds:.1} 秒", "{seconds:.1} s later"),
    }
}
