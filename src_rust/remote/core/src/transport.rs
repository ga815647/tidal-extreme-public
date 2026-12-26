//! Playback commands that only act on the target the listener saw.

use crate::contract::{PendingTarget, Version};
use crate::feed::has_playback_target;
use crate::io::{AbortSignal, Host, Request, Response};
use serde_json::{json, Value};

pub const STATUS_TIMEOUT: u32 = 6500;

#[derive(Clone, Copy, Debug, PartialEq)]
pub enum Action {
    Pause,
    Resume,
    Next,
    Prev,
    Seek(f64),
}

impl Action {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Pause => "pause",
            Self::Resume => "resume",
            Self::Next => "next",
            Self::Prev => "prev",
            Self::Seek(_) => "seek",
        }
    }

    pub fn navigates(self) -> bool {
        matches!(self, Self::Next | Self::Prev)
    }
}

#[derive(Clone, Debug)]
pub struct Reply {
    pub body: Value,
    pub version: Version,
    pub conflict: bool,
}

/// The outcome is unknown, or the target had already changed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TransportError {
    pub conflict: bool,
}

pub fn read_version(response: &Response) -> Option<Version> {
    let number = |name| {
        let digits = response.header(name)?;
        let plain = !digits.is_empty() && digits.bytes().all(|c| c.is_ascii_digit());
        digits.parse::<u64>().ok().filter(|&n| plain && n < 1 << 53)
    };
    Some(Version {
        epoch: response.header("X-Srova-Playback-Epoch").filter(|e| !e.is_empty())?.to_owned(),
        seq: number("X-Srova-Playback-Revision")?,
        seek: number("X-Srova-Playback-Seek-Revision")?,
    })
}

/// Send one command. It is never repeated, whatever happens to the reply.
pub async fn conditional(
    host: &dyn Host,
    action: Action,
    target: &str,
    pending: &PendingTarget,
) -> Result<Reply, TransportError> {
    let mut payload = json!({"action": action.as_str(), "expected_target": target});
    match (action, pending) {
        (Action::Seek(position), _) => payload["position"] = json!(position),
        (_, PendingTarget::Unsupported) => {}
        (_, PendingTarget::Empty) => payload["expected_pending_target"] = Value::Null,
        (_, PendingTarget::Target(pending)) => payload["expected_pending_target"] = json!(pending),
    }
    let request = Request::post("/api/playback/transport", payload, STATUS_TIMEOUT, AbortSignal::default());
    let response = host.request(request).await.map_err(|_| TransportError { conflict: false })?;
    let conflict = response.status == 409;
    let error = TransportError { conflict };
    // Only navigation may read a conflict, to tell the listener what happened.
    let readable = response.ok() || (conflict && action.navigates());
    if !readable {
        return Err(error);
    }
    let body = response.json().ok_or(error)?;
    let version = read_version(&response).ok_or(error)?;
    let answered = body["ok"].is_boolean() && has_playback_target(&body);
    let refused = body["ok"] == false && body["error"] == "playback_target_changed";
    if answered && (refused || !conflict) {
        Ok(Reply { body, version, conflict })
    } else {
        Err(error)
    }
}
