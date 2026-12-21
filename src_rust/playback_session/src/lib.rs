//! Versioned, single-owner TIDAL playback policy. Serialize calls to Session::apply.
//! Workers own bytes and handles. Commands and replies contain session-local IDs
//! only, so the host must fence callbacks and playback targets by process epoch.
#![forbid(unsafe_code)]

mod queue;
pub mod route_policy;
mod session;
pub mod source;
pub mod transfer;
pub use queue::*;
pub use session::Session;

pub const API_VERSION: u32 = 8;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RequestId(pub u64);
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Generation(pub u64);
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ObjectId(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Binding {
    pub request_id: RequestId,
    pub generation: Generation,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Stage {
    Downloading,
    WaitingForStop,
    Decoding,
    Loading,
}
impl Stage {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Downloading => "downloading",
            Self::WaitingForStop => "waiting_for_stop",
            Self::Decoding => "decoding",
            Self::Loading => "loading",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Pending {
    pub request_id: RequestId,
    pub track_id: TrackId,
    pub occurrence: usize,
    pub stage: Stage,
    pub object: ObjectId,
    pub autoplay: bool,
    pub position_us: u64,
    /// Validated at PcmReady and acknowledged only by LoadedAtRate.
    pub start_frame: u64,
    pub(crate) restore_repeat: Option<Repeat>,
    pub(crate) proposed: Queue,
}

/// Public pending fields consumed by next/contract.js. Keep IDs lossless in JS.
#[allow(non_snake_case)]
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PendingStatus {
    pub requestId: String,
    pub trackId: String,
    pub occurrence: usize,
    pub stage: &'static str,
    pub autoplay: bool,
}

impl Pending {
    pub fn queue_key(&self) -> QueueKey {
        self.proposed.key()
    }

    pub fn status(&self) -> PendingStatus {
        PendingStatus {
            requestId: self.request_id.0.to_string(),
            trackId: self.track_id.0.to_string(),
            occurrence: self.occurrence,
            stage: self.stage.as_str(),
            autoplay: self.autoplay,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Prefetched {
    pub object: ObjectId,
    pub row: Row,
    pub ready: bool,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Phase {
    Loading,
    Loaded,
    Playing,
    Controlling { command: Command, was_paused: bool },
    Paused,
    Stopping,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Target {
    Output(Binding),
    Pending(RequestId),
    /// Legacy next/previous relative to a failed load, never an output owner.
    Rejected(RequestId),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Command {
    Next,
    Previous,
    Stop,
    Pause,
    Resume,
    /// Absolute PCM frame. Preserve paused state.
    Seek(u64),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Pcm {
    pub sample_rate: u32,
    pub frames: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Output {
    pub binding: Binding,
    pub phase: Phase,
    pub completed_frames: u64,
    /// Absent only for legacy events without format evidence.
    pub pcm: Option<Pcm>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Reason {
    Capacity,
    NoLossless,
    Source,
    Download,
    Decode,
    Output,
    DeviceLost,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Failure {
    pub request_id: RequestId,
    pub row: Row,
    pub reason: Reason,
    /// Revalidate the proposed order version before navigating this failure.
    pub rejected_load: Option<QueueKey>,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct Snapshot {
    /// Last confirmed order and cursor, even after a failure or stop.
    pub queue: Option<Queue>,
    pub repeat: Repeat,
    pub pending: Option<Pending>,
    pub prefetch: Option<Prefetched>,
    pub output: Option<Output>,
    pub error: Option<Failure>,
    pub last_skip: Option<Failure>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Input {
    /// Explicit new playback, including replacing an empty queue.
    Play(Vec<TrackId>, usize),
    /// Owner checks the expected version before applying on its serialized
    /// loop. The visible cursor, canonical order and repeat commit together.
    Restore {
        tracks: Vec<TrackId>,
        cursor: usize,
        repeat: Repeat,
        shuffled: bool,
        position_us: u64,
        visible_order: Vec<usize>,
        /// In canonical order. Omitted for legacy all-playable selections.
        playable: Option<Vec<bool>>,
    },
    /// Conditional replacement of an existing queue on successful load.
    Replace(QueueKey, Vec<TrackId>, usize),
    Append(QueueKey, Vec<TrackId>),
    /// Eligibility in append order. Existing IDs cannot change eligibility.
    AppendFlags(QueueKey, Vec<TrackId>, Vec<bool>),
    /// One guarded batch immediately after the committed cursor.
    InsertNext(QueueKey, Vec<TrackId>, Vec<bool>),
    Reorder(QueueKey, usize, usize),
    Remove(QueueKey, usize),
    Jump(QueueKey, usize),
    /// Legacy row taps accept an already validated rendered cursor across
    /// playback commits, but never across a change in queue order/version.
    LegacyJump(QueueKey, usize),
    Next(Binding),
    Previous(Binding),
    /// Both controller generations use the same fenced command path.
    Transport(Target, Command),
    /// Confirm the new binding and absolute frame after a transport command.
    Controlled(Binding, u64),
    SetRepeat(Repeat),
    /// A permutation of original indices, or None to restore original order.
    Shuffle(QueueKey, Option<Vec<usize>>),
    Prefetch(Binding),
    /// Unconditional owner stop, including pending preparation.
    Stop,
    /// Revoke the entire account scope. Never recycle IDs on the same host.
    Relogin,
    /// Entire verified compressed object in RAM.
    Downloaded(ObjectId),
    DownloadFailed(ObjectId),
    /// A v2 refusal or AAC offer needs foreground verification. This is
    /// permission to repurpose the idle prefetch slot, never to skip a row.
    PrefetchDeferred(ObjectId),
    /// Legacy replay when format evidence is unavailable.
    Decoded(RequestId),
    /// Worker has closed the preparation window and sealed validated PCM.
    PcmReady(RequestId, Pcm),
    DecodeFailed(RequestId),
    CapacityFailed(RequestId),
    /// Positive full-track evidence for the selected request, never just a 403.
    NoLossless(RequestId),
    /// Selected media route exhausted after bounded recovery.
    RouteFailed(RequestId),
    TrackUnavailable(RequestId),
    InvalidRecording(RequestId),
    /// No verified source. Do not advance on an ambiguous provider error.
    SourceFailed(RequestId),
    Loaded(Binding),
    /// Actual bound rate. Required for PcmReady.
    LoadedAtRate(Binding, u32),
    Frames(Binding, u64),
    OutputFailed(Binding),
    DeviceLost(Binding),
    /// Quiescence acknowledged, including for a revoked, unexecuted load.
    Stopped(Binding),
    /// Only report a verified last OUT, including on the watchdog path.
    Ended(Binding),
    WatchdogEnd(Binding),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Work {
    /// Object IDs are subscriptions, never authorization or cache keys.
    Fetch(ObjectId, Row),
    /// Revoke foreground work. Workers serialize decodes and release canceled
    /// results locally. The output owns any already-bound pages.
    Cancel(RequestId, ObjectId),
    CancelPrefetch(ObjectId),
    StopOutput(Binding),
    Decode(RequestId, ObjectId),
    /// Revalidate with Session::can_load immediately before binding.
    Load(Binding),
    LoadPaused(Binding),
    /// Serialize operations on one PCM owner. Fence callbacks by the new
    /// generation and acknowledge with Controlled or OutputFailed(new).
    /// A StopOutput(new) must also quiesce the predecessor if control
    /// was revoked before execution. Check can_control immediately first.
    Control(Binding, Binding, Command),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Applied,
    Conflict,
    Ignored,
}

impl Outcome {
    /// For the legacy conditional transport and queue handlers.
    pub fn http_status(self) -> u16 {
        match self {
            Self::Conflict => 409,
            Self::Applied | Self::Ignored => 200,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Transition {
    pub version: u32,
    pub outcome: Outcome,
    pub snapshot: Snapshot,
    pub work: Vec<Work>,
}
