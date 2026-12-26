//! One accepted status or track-committed payload, without a clock or cached metadata.

use crate::json::{id, positive, safe_int, seconds, text, truthy};
use serde_json::Value;

/// Why a command did not take effect. An ambiguous outcome must never be replayed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum IntentError {
    Conflict,
    Unconfirmed,
    InvalidQueue,
    EmptyQueue,
    PendingQueue,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Version {
    pub epoch: String,
    pub seq: u64,
    pub seek: u64,
}

impl Version {
    pub fn read(v: &Value) -> Option<Self> {
        Some(Self { epoch: text(&v["epoch"])?, seq: safe_int(&v["seq"])?, seek: safe_int(&v["seek"])? })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Playing,
    Paused,
    Preparing,
    Idle,
    Error,
    Confirming,
}

impl Phase {
    /// A track is loaded, whether or not it is moving.
    pub fn active(self) -> bool {
        matches!(self, Self::Playing | Self::Paused)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Repeat {
    Off,
    One,
    All,
}

impl Repeat {
    pub fn read(v: &Value) -> Option<Self> {
        match v.as_str()? {
            "off" => Some(Self::Off),
            "one" => Some(Self::One),
            "all" => Some(Self::All),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Off => "off",
            Self::One => "one",
            Self::All => "all",
        }
    }
}

/// The selection a command may cancel. An older host does not check it at all.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PendingTarget {
    Unsupported,
    Empty,
    Target(String),
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Receipt {
    pub request_id: String,
    pub track_id: String,
    pub occurrence: u64,
    pub reason: &'static str,
}

impl Receipt {
    fn read(row: &Value) -> Option<Self> {
        const REASONS: [&str; 7] =
            ["capacity", "no_lossless", "source", "download", "decode", "output", "device_lost"];
        let reason = row["reason"].as_str()?;
        Some(Self {
            request_id: id(&row["requestId"])?,
            track_id: id(&row["trackId"])?,
            occurrence: safe_int(&row["occurrence"])?,
            reason: REASONS.into_iter().find(|&known| known == reason)?,
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Pending {
    pub request_id: String,
    pub track_id: String,
    pub occurrence: Option<u64>,
    pub stage: Option<String>,
    pub index: Option<u64>,
    pub activity: Option<String>,
    pub percent: Option<u64>,
    pub title: Option<String>,
    pub autoplay: Option<bool>,
}

impl Pending {
    fn read(v: &Value) -> Option<Self> {
        Some(Self {
            request_id: id(&v["requestId"])?,
            track_id: id(&v["trackId"])?,
            occurrence: safe_int(&v["occurrence"]),
            stage: text(&v["stage"]),
            index: safe_int(&v["index"]),
            activity: text(&v["activity"]),
            percent: safe_int(&v["percent"]).filter(|&n| n <= 100),
            title: text(&v["title"]),
            autoplay: v["autoplay"].as_bool(),
        })
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Output {
    pub actual: String,
    /// None until the host confirms how many frames reached the output.
    pub completed_frames: Option<u64>,
    pub rate: Option<u64>,
    pub bit_depth: Option<u64>,
    pub channels: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Track {
    pub id: String,
    pub title: Option<String>,
    pub artist: Option<String>,
    pub artist_id: Option<String>,
    pub album: Option<String>,
    pub album_id: Option<String>,
    pub cover: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SourceQuality {
    pub codec: String,
    pub rate: Option<u64>,
    pub bit_depth: Option<u64>,
    pub bitrate_kbps: Option<u64>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Dac {
    pub driver: Option<String>,
    pub device: Option<String>,
    pub selected: Option<bool>,
    pub available: Option<bool>,
    pub configured_name: Option<String>,
    /// Known only while a proof covers the device in use.
    pub name: Option<String>,
}

impl Dac {
    fn read(body: &Value, allow_proof: bool) -> Option<Self> {
        let (driver, device) = (text(&body["alsa_driver"]), text(&body["alsa_device"]));
        let selected = body["output_selected"].as_bool();
        if device.is_none() && selected.is_none() {
            return None;
        }
        let proof = &body["dac_availability"];
        let matches = allow_proof
            && driver.is_some()
            && device.is_some()
            && selected != Some(false)
            && proof["output_selected"] == true
            && proof["alsa_driver"].as_str() == driver.as_deref()
            && proof["alsa_device"].as_str() == device.as_deref()
            && proof["dac_name"] == body["dac_name"];
        let available = proof["device_available"].as_bool().filter(|_| matches);
        let configured_name = text(&body["dac_name"]).filter(|name| {
            selected == Some(true) && driver.is_some() && device.as_ref().is_some_and(|d| d != name)
        });
        Some(Self {
            selected: if matches { Some(true) } else { selected },
            available,
            configured_name,
            name: text(&proof["dac_name"]).filter(|_| available == Some(true)),
            driver,
            device,
        })
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Snapshot {
    pub version: Option<Version>,
    /// Identifies this playback of the track. Commands are only valid against it.
    pub target: Option<String>,
    pub track_id: Option<String>,
    pub phase: Phase,
    pub position: Option<f64>,
    pub duration: Option<f64>,
    pub source: Option<String>,
    pub live: bool,
    pub output: Option<Output>,
    pub output_generation: Option<u64>,
    pub queue_index: Option<u64>,
    pub queue_length: Option<u64>,
    pub queue_version: Option<String>,
    pub track: Option<Track>,
    pub source_quality: Option<SourceQuality>,
    pub dac: Option<Dac>,
    /// None while the source is unknown.
    pub can_seek: Option<bool>,
    pub shuffle: Option<bool>,
    pub repeat: Option<Repeat>,
    pub failed_selection: Option<Receipt>,
    pub last_skip: Option<Receipt>,
    pub pending_target: PendingTarget,
    pub pending: Option<Pending>,
}

impl Snapshot {
    /// A TIDAL track rather than a broadcast or another source.
    pub fn tidal(&self) -> bool {
        self.source.as_deref() == Some("tidal") && !self.live
    }
}

fn read_phase(body: &Value, position: Option<f64>, duration: Option<f64>, output: Option<&Output>) -> Phase {
    let state = body["playback_state"].as_str().unwrap_or_default();
    let playing = body["playing"].as_bool();
    if truthy(&body["prepared_output_error"]) || matches!(state, "error" | "unavailable") {
        return Phase::Error;
    }
    if truthy(&body["tidal_memory_pending"]) || matches!(state, "preparing" | "waiting_network") {
        return Phase::Preparing;
    }
    if state == "idle" {
        return Phase::Idle;
    }
    if body["current_track_valid"] != true {
        return Phase::Confirming;
    }
    if state == "paused" && playing == Some(false) {
        return Phase::Paused;
    }
    let ended = duration.is_some_and(|d| d > 0.0 && position.unwrap_or(0.0) >= d);
    // A binding can be reported before the first completed USB transfer.
    let audible = output.is_some_and(|o| o.completed_frames.unwrap_or(0) > 0);
    if state == "playing" && playing == Some(true) && !ended && audible {
        Phase::Playing
    } else {
        Phase::Confirming
    }
}

pub fn normalize(body: &Value, version: Option<Version>) -> Snapshot {
    let source = text(&body["source"]);
    let tidal = source.as_deref() == Some("tidal");
    let track_id = id(&body["current_track_id"]);
    let (position, duration) = (seconds(&body["position"]), seconds(&body["duration"]));
    let live =
        body["radio_mode"] == true || source.as_deref() == Some("radio") || body["context_type"] == "radio";
    let valid = tidal && !live && body["current_track_valid"] == true && track_id.is_some();
    let active = valid
        && !truthy(&body["tidal_memory_pending"])
        && !truthy(&body["prepared_output_error"])
        && matches!(body["playback_state"].as_str(), Some("playing" | "paused"));
    let known = |v: &'static str| if active { &body[v] } else { &Value::Null };
    let route = known("prepared_output");
    let output_generation = safe_int(&route["generation"]);
    let output = output_generation.and(text(&route["actual"])).map(|actual| Output {
        actual,
        completed_frames: safe_int(&route["completed_frames"]).filter(|_| route["completion_known"] == true),
        rate: positive(&body["output_sample_rate"]),
        bit_depth: positive(&body["output_bit_depth"]),
        channels: positive(&body["output_channels"]),
    });
    let phase = read_phase(body, position, duration, output.as_ref());
    let target = text(&body["playback_target"])
        .filter(|_| version.is_some() && valid && !matches!(phase, Phase::Idle | Phase::Error));
    let quality = known("tidal_source_quality");
    let aac = quality["codec"] == "AAC";
    let selection = |field: &str| if tidal { Receipt::read(&body[field]) } else { None };
    let pending = if tidal { &body["pending"] } else { &Value::Null };
    let proven = version.is_some()
        && phase == Phase::Playing
        && output.as_ref().is_some_and(|o| o.actual == "source-pages");
    Snapshot {
        phase,
        position,
        duration,
        live,
        output_generation,
        queue_index: safe_int(&body["queue_index"]),
        queue_length: safe_int(&body["queue_length"]),
        queue_version: text(&body["queue_version"]),
        track: track_id.clone().map(|id_| Track {
            id: id_,
            title: text(&body["title"]),
            artist: text(&body["artist"]),
            artist_id: id(&body["artist_id"]),
            album: text(&body["album"]),
            album_id: id(&body["album_id"]),
            cover: text(&body["cover"]),
        }),
        source_quality: text(&quality["codec"]).map(|codec| SourceQuality {
            codec,
            rate: positive(&quality["sample_rate"]),
            // The decoded depth says nothing about a lossy source.
            bit_depth: positive(&quality["bit_depth"]).filter(|_| !aac),
            bitrate_kbps: positive(&quality["bitrate_bps"])
                .filter(|_| aac)
                .map(|bps| (bps + 500) / 1000)
                .filter(|&kbps| kbps > 0),
        }),
        dac: Dac::read(body, proven),
        can_seek: source.is_some().then(|| {
            target.is_some()
                && active
                && !truthy(pending)
                && body["can_seek"] != false
                && duration.is_some_and(|d| d > 0.0)
                && position.is_some()
                && phase.active()
        }),
        shuffle: body["shuffle"].as_bool(),
        repeat: Repeat::read(&body["repeat"]),
        failed_selection: selection("failed_selection"),
        last_skip: selection("last_skip"),
        pending_target: if body["pending_guard_supported"] == true {
            text(&pending["target"]).map_or(PendingTarget::Empty, PendingTarget::Target)
        } else {
            PendingTarget::Unsupported
        },
        pending: Pending::read(pending),
        version,
        target,
        track_id,
        source,
        output,
    }
}
