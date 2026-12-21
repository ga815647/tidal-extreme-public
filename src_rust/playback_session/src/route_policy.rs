//! One policy per scheduler TransferId. Serialize inputs on the controller,
//! outside the audio thread. Snapshot enabled routes at start. Recheck grants
//! before every dispatch and send Cancel on revocation, preemption or drain.
//! Only Exited releases a worker, including its in-flight parts and assembly.
use crate::source::MediaRoute;
use crate::transfer::TransferId;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Fixed(MediaRoute),
    /// Reusable grant, bounded retries on the operator's route only.
    Pinned(MediaRoute),
    Auto(MediaRoute),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Enabled {
    pub direct: bool,
    pub warp: bool,
}

impl Enabled {
    fn allows(self, route: MediaRoute) -> bool {
        match route {
            MediaRoute::Direct => self.direct,
            MediaRoute::Warp => self.warp,
        }
    }
}

fn other(route: MediaRoute) -> MediaRoute {
    match route {
        MediaRoute::Direct => MediaRoute::Warp,
        MediaRoute::Warp => MediaRoute::Direct,
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Limits {
    pub cooldown_ms: u64,
    pub max_switches: u16,
    /// Every dispatch after the initial Receive counts, even after reconnect.
    pub max_retries: u16,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Attempt {
    pub id: TransferId,
    pub index: u16,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Probe {
    /// One mandatory missing DASH piece within the worker's remaining RAM.
    NextPiece { sequence: u64, limit: u64 },
    /// Offer only with a strong validator for this object. Require If-Range,
    /// matching 206, validator and exact Content-Range. Reject a 200 at headers.
    StrongRange { offset: u64, length: u64 },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Outcome {
    Complete,
    /// Route-specific outage, e.g. a dead local proxy. Not a shared link loss.
    Unavailable,
    Transient,
    /// Remaining mandatory delay in milliseconds, rounded up at the source.
    RetryAfter(u64),
    Unauthorized,
    Fatal,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Event {
    /// Supply initial connectivity and subsequent changes, including shared
    /// outages before classifying any coincident worker failure.
    Online(bool),
    Stalled(Attempt),
    Exited(Attempt, Outcome),
    Wake,
    Cancel,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Failure {
    Unavailable,
    Transient,
    RefreshSource,
    RetryLimit,
    Cancelled,
    Fatal,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Effect {
    /// Reuse validated progress, never start a second full transfer.
    Receive(Attempt, MediaRoute),
    Stop(Attempt),
    Finished(Result<(), Failure>),
}

#[derive(Clone, Copy)]
enum Stop {
    Stall,
    Offline,
    Cancel,
}

#[derive(Clone, Copy)]
enum Phase {
    Waiting,
    Receiving,
    Stopping(Stop),
    Done,
}

pub struct Policy {
    limits: Limits,
    route: MediaRoute,
    fixed: bool,
    pinned: bool,
    switches_left: u16,
    attempt: Attempt,
    phase: Phase,
    online: bool,
    now: u64,
    retry_at: u64,
    cooldown_until: u64,
}

impl Policy {
    /// None if the forced route is disabled or no enabled route remains.
    pub fn new(id: TransferId, mode: Mode, enabled: Enabled, limits: Limits) -> Option<Self> {
        let route = match mode {
            Mode::Fixed(r) | Mode::Pinned(r) => r,
            Mode::Auto(r) if enabled.allows(r) => r,
            Mode::Auto(r) => other(r),
        };
        if !enabled.allows(route) {
            return None;
        }
        let switches_left = if matches!(mode, Mode::Auto(_)) && enabled.allows(other(route)) {
            limits.max_switches
        } else {
            0
        };
        Some(Self {
            limits,
            route,
            fixed: matches!(mode, Mode::Fixed(_)),
            pinned: matches!(mode, Mode::Pinned(_)),
            switches_left,
            attempt: Attempt { id, index: 0 },
            phase: Phase::Waiting,
            online: false,
            now: 0,
            retry_at: 0,
            cooldown_until: 0,
        })
    }

    pub fn next_wake_ms(&self) -> Option<u64> {
        (matches!(self.phase, Phase::Waiting) && self.online).then_some(self.retry_at)
    }

    /// The worker supplies its one-shot inactivity deadline. No timer for a
    /// fixed path, disabled alternate, exhausted budget or retired worker.
    pub fn stall_deadline(&self, at: u64) -> Option<u64> {
        (matches!(self.phase, Phase::Receiving)
            && self.switches_left > 0
            && self.attempt.index < self.limits.max_retries)
            .then_some(at.max(self.cooldown_until))
    }

    pub fn apply(&mut self, now_ms: u64, event: Event) -> Option<Effect> {
        // Never let a late callback advance a different worker's deadlines.
        match event {
            _ if matches!(self.phase, Phase::Done) => return None,
            Event::Stalled(a)
                if a != self.attempt || self.stall_deadline(0).map_or(true, |at| now_ms < at) =>
            {
                return None
            }
            Event::Exited(a, _) if a != self.attempt || matches!(self.phase, Phase::Waiting) => {
                return None
            }
            _ => {}
        }
        self.now = self.now.max(now_ms);
        match event {
            Event::Online(online) => {
                self.online = online;
                if online {
                    self.receive()
                } else {
                    self.stop(Stop::Offline)
                }
            }
            Event::Wake => self.receive(),
            Event::Cancel => self.stop(Stop::Cancel),
            Event::Stalled(_) => self.stop(Stop::Stall),
            Event::Exited(_, outcome) => self.exited(outcome),
        }
    }

    fn receive(&mut self) -> Option<Effect> {
        if !matches!(self.phase, Phase::Waiting) || !self.online || self.now < self.retry_at {
            return None;
        }
        self.phase = Phase::Receiving;
        Some(Effect::Receive(self.attempt, self.route))
    }

    fn stop(&mut self, reason: Stop) -> Option<Effect> {
        match self.phase {
            Phase::Waiting if matches!(reason, Stop::Cancel) => {
                self.finish(Err(Failure::Cancelled))
            }
            Phase::Waiting | Phase::Done | Phase::Stopping(Stop::Cancel) => None,
            Phase::Stopping(previous) => {
                if matches!(reason, Stop::Cancel) || matches!(previous, Stop::Stall) {
                    self.phase = Phase::Stopping(reason);
                }
                None
            }
            Phase::Receiving => {
                self.phase = Phase::Stopping(reason);
                Some(Effect::Stop(self.attempt))
            }
        }
    }

    fn finish(&mut self, result: Result<(), Failure>) -> Option<Effect> {
        self.phase = Phase::Done;
        Some(Effect::Finished(result))
    }

    fn cooldown(&mut self) {
        self.cooldown_until = self.now.saturating_add(self.limits.cooldown_ms.max(1));
    }

    fn switch(&mut self) {
        self.route = other(self.route);
        self.switches_left -= 1;
        self.cooldown();
    }

    fn exited(&mut self, outcome: Outcome) -> Option<Effect> {
        let phase = self.phase;
        if matches!(phase, Phase::Stopping(Stop::Cancel)) {
            return self.finish(Err(Failure::Cancelled));
        }
        match outcome {
            Outcome::Unauthorized => return self.finish(Err(Failure::RefreshSource)),
            Outcome::Fatal => return self.finish(Err(Failure::Fatal)),
            Outcome::RetryAfter(ms) => {
                let Some(at) = self.now.checked_add(ms) else {
                    return self.finish(Err(Failure::RetryLimit));
                };
                self.retry_at = at;
            }
            Outcome::Complete => return self.finish(Ok(())),
            _ if matches!(phase, Phase::Stopping(Stop::Offline)) => {}
            Outcome::Unavailable | Outcome::Transient if self.pinned => {
                // Retry only after the receive exits. RetryAfter above takes precedence.
                let delay = self
                    .limits
                    .cooldown_ms
                    .max(1)
                    .saturating_mul(u64::from(self.attempt.index) + 1);
                self.retry_at = self.now.saturating_add(delay);
            }
            Outcome::Unavailable => {
                if self.switches_left == 0 || self.now < self.cooldown_until {
                    return self.finish(Err(Failure::Unavailable));
                }
                self.switch();
            }
            Outcome::Transient if self.fixed => return self.finish(Err(Failure::Transient)),
            Outcome::Transient => {}
        }
        if self.attempt.index >= self.limits.max_retries {
            return self.finish(Err(Failure::RetryLimit));
        }
        self.attempt.index += 1;
        self.phase = Phase::Waiting;
        self.receive()
    }
}
