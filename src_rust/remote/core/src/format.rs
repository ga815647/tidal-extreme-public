//! Text the player shows for times and failed selections.

use crate::contract::Receipt;

/// Minutes and seconds, or a dash while the time is unknown.
pub fn clock(seconds: Option<f64>) -> String {
    seconds
        .filter(|s| s.is_finite())
        .map_or_else(|| "—".into(), |s| format!("{}:{:02}", (s / 60.0).floor(), (s % 60.0).floor()))
}

pub fn selection_notice(failed: Option<&Receipt>, skipped: Option<&Receipt>) -> String {
    fn describe(row: Option<&Receipt>, suffix: &str) -> Option<String> {
        let row = row.filter(|row| {
            let id = row.track_id.as_bytes();
            id.len() <= 20 && id.iter().all(u8::is_ascii_digit) && id.first().is_some_and(|&c| c != b'0')
        })?;
        let reason = match row.reason {
            "capacity" => "音訊記憶體不足",
            "download" => "下載失敗",
            "decode" => "解碼失敗",
            "no_lossless" => "此曲沒有可用的無損音源",
            "source" => "無法取得完整音源",
            "output" => "輸出失敗",
            "device_lost" => "裝置已中斷",
            _ => return None,
        };
        Some(format!("#{} {reason}{suffix}", row.track_id))
    }
    let notices = [describe(failed, ""), describe(skipped, "，已略過")];
    notices.into_iter().flatten().collect::<Vec<_>>().join(" · ")
}
