//! Single-owner media scheduling. The session controller serializes events and
//! owns all media, grants and clocks. One worker may fetch several parts, but
//! never compete with a second object. All times are monotonic milliseconds.
use crate::{ObjectId, RequestId};

/// Worker attempt within a session. Independent of the DAC binding generation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TransferId {
    pub object: ObjectId,
    pub generation: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Selection {
    Manual,
    Natural,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Purpose {
    Target(Selection),
    Next,
    Later,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Media {
    pub object: ObjectId,
    /// Complete sink byte bound. Also a conservative size when length is unknown.
    pub limit: u64,
    /// Extra simultaneous storage, including all out-of-order DASH parts.
    pub assembly: u64,
}

/// Authorized outstanding demand only. Reuse the same object and bounds to
/// promote an in-flight fetch. Send an empty plan to stop or revoke all work.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Plan {
    pub target: Option<(Media, Selection)>,
    pub next: Option<Media>,
    pub later: Option<Media>,
    /// RAM budget for this scheduler, including its current reservation,
    /// excluding PCM, retained media, other allocations and worker overhead.
    pub available: u64,
    /// Some while playing. The timestamp is for offline diagnostics only.
    pub end_ms: Option<u64>,
}

impl Plan {
    fn first(&self) -> Option<(Media, Purpose)> {
        self.target
            .map(|(media, origin)| (media, Purpose::Target(origin)))
            .or_else(|| self.next.map(|media| (media, Purpose::Next)))
            .or_else(|| self.later.map(|media| (media, Purpose::Later)))
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Sample {
    /// Accepted contiguous bytes. Duplicates and bytes beyond a gap never count.
    pub prefix: u64,
    pub buffered: u64,
    pub first_missing: Option<u64>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Event {
    PlanChanged(Plan),
    /// Establish a verified retained prefix, or zero after discarding it on
    /// restart. Send in order with progress, after old part callbacks are fenced.
    Baseline(TransferId, u64),
    Progress(TransferId, Sample),
    /// Terminal acknowledgement only after receive AND assembly have exited.
    /// Ok reports the complete, verified sink length. Drop any result that
    /// does not receive a Ready effect before dispatching another Start.
    Finished(TransferId, Result<u64, ()>),
    /// Serialize decode windows. After output quiescence, await Drained for
    /// this request even if the source was already cached or the decode revoked.
    Drain(RequestId),
    /// After decode exits (or is abandoned) and Drained has been received.
    Resume(RequestId),
    /// Start an admitted receive after offline/backoff time. Retain the
    /// high water mark across retries so replay cannot reset the timer.
    Receiving(TransferId),
    /// Successfully staged bytes through the first missing DASH fragment.
    Accepted(TransferId, u64),
    /// One-shot from next_wake_ms.
    Wake,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Effect {
    /// Recheck authorization and enforce BOTH byte limits before writing.
    Start(TransferId, Media, Purpose),
    Cancel(TransferId),
    InsufficientRam(ObjectId),
    /// Transfer ownership to the controller. After Ready or Failed send a
    /// fresh PlanChanged accounting for any retained bytes and subscriptions.
    Ready(TransferId, Purpose, u64),
    Failed(TransferId, Purpose),
    Drained(RequestId),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Forecast {
    pub id: TransferId,
    pub purpose: Purpose,
    pub sample: Sample,
    pub idle_ms: u64,
    pub stalled: bool,
    pub bytes_per_second: Option<u64>,
    pub eta_ms: Option<u64>,
    pub on_time: Option<bool>,
}

struct Attempt {
    id: TransferId,
    purpose: Purpose,
    media: Media,
    sample: Sample,
    // Restoring bytes rebases throughput, but only new bytes reset a stall.
    rate_since_ms: u64,
    advanced_ms: u64,
    accepted: u64,
    rate: Option<u64>,
}

impl Attempt {
    fn advance(&mut self, now: u64, bytes: u64) {
        if bytes > self.accepted {
            self.accepted = bytes;
            self.advanced_ms = now;
        }
    }

    fn update(&mut self, now: u64, sample: Sample) {
        if sample.prefix < self.sample.prefix {
            return;
        }
        let delta = sample.prefix - self.sample.prefix;
        if delta > 0 {
            let elapsed = now - self.rate_since_ms;
            if elapsed > 0 {
                self.rate = Some(narrow(u128::from(delta) * 1000 / u128::from(elapsed)));
            }
            self.rate_since_ms = now;
            self.advance(now, sample.prefix);
        }
        self.sample = sample;
    }
}

fn narrow(value: u128) -> u64 {
    value.try_into().unwrap_or(u64::MAX)
}

#[cfg(test)]
thread_local! { static ESTIMATES: std::cell::Cell<usize> = const {std::cell::Cell::new(0)}; }

fn estimate_ms(bytes: u64, rate: Option<u64>) -> Option<u64> {
    #[cfg(test)]
    ESTIMATES.with(|n| n.set(n.get() + 1));
    if bytes == 0 {
        return Some(0);
    }
    let rate = rate.filter(|&n| n > 0)?;
    Some(narrow(
        (u128::from(bytes) * 1000).div_ceil(u128::from(rate)),
    ))
}

pub struct Scheduler {
    now: u64,
    stall_ms: u64,
    generation: u64,
    plan: Plan,
    active: Option<Attempt>,
    cancelling: Option<TransferId>,
    invalid_media: Option<Media>,
    gate: Option<RequestId>,
    admitted_later: Option<Media>,
}

impl Scheduler {
    /// One-shot idle timeout for the receiving worker.
    pub fn new(stall_ms: u64) -> Self {
        Self {
            now: 0,
            stall_ms: stall_ms.max(1),
            generation: 0,
            plan: Plan::default(),
            active: None,
            cancelling: None,
            invalid_media: None,
            gate: None,
            admitted_later: None,
        }
    }

    pub fn apply(&mut self, now_ms: u64, event: Event) -> Vec<Effect> {
        // Ignore stale callbacks before advancing the timer horizon. Otherwise
        // rearming next_wake_ms could skip a due stall or deadline entirely.
        let active = self.active.as_ref().map(|a| a.id);
        match event {
            Event::Receiving(id)
            | Event::Accepted(id, _)
            | Event::Baseline(id, _)
            | Event::Progress(id, _)
                if active != Some(id) =>
            {
                return vec![]
            }
            Event::Finished(id, _) if active != Some(id) && self.cancelling != Some(id) => {
                return vec![]
            }
            Event::Drain(_) if self.gate.is_some() => return vec![],
            Event::Resume(req) if self.gate != Some(req) || self.cancelling.is_some() => {
                return vec![]
            }
            _ => {}
        }
        self.now = self.now.max(now_ms);
        match event {
            Event::PlanChanged(plan) => {
                if plan.end_ms.is_none()
                    || plan.later != self.admitted_later
                    || plan.next.is_some()
                    || plan.target.is_some()
                {
                    self.admitted_later = None;
                }
                self.plan = plan;
            }
            Event::Receiving(_) => self.active.as_mut().unwrap().advanced_ms = self.now,
            Event::Accepted(_, bytes) => {
                let a = self.active.as_mut().unwrap();
                if bytes > a.media.limit {
                    self.invalid_media = Some(a.media);
                    return self.cancel();
                }
                a.advance(self.now, bytes);
            }
            Event::Baseline(_, prefix) => {
                let a = self.active.as_mut().unwrap();
                if prefix > a.media.limit {
                    self.invalid_media = Some(a.media);
                    return self.cancel();
                }
                a.sample = Sample {
                    prefix,
                    ..Sample::default()
                };
                a.accepted = a.accepted.max(prefix);
                a.rate_since_ms = self.now;
                a.rate = None;
            }
            Event::Progress(_, sample) => {
                let a = self.active.as_mut().unwrap();
                if sample.buffered > a.media.assembly
                    || sample.prefix > a.media.limit
                    || sample.buffered > a.media.limit - sample.prefix
                {
                    self.invalid_media = Some(a.media);
                    return self.cancel();
                }
                a.update(self.now, sample);
            }
            Event::Finished(id, result) => return self.finish(id, result),
            Event::Drain(req) => {
                self.admitted_later = None;
                self.gate = Some(req);
                self.plan = Plan::default();
                if self.active.is_none() && self.cancelling.is_none() {
                    return vec![Effect::Drained(req)];
                }
                return self.cancel();
            }
            Event::Resume(_) => self.gate = None,
            Event::Wake => {}
        }
        self.schedule()
    }

    fn cancel(&mut self) -> Vec<Effect> {
        let Some(a) = self.active.take() else {
            return vec![];
        };
        self.cancelling = Some(a.id);
        vec![Effect::Cancel(a.id)]
    }

    fn finish(&mut self, id: TransferId, result: Result<u64, ()>) -> Vec<Effect> {
        if self.cancelling == Some(id) {
            self.cancelling = None;
            let invalid_media = self.invalid_media.take();
            if let Some(req) = self.gate {
                return vec![Effect::Drained(req)];
            }
            if let Some((media, purpose)) = self.plan.first() {
                if invalid_media == Some(media) {
                    self.plan = Plan::default();
                    return vec![Effect::Failed(id, purpose)];
                }
            }
            return self.schedule();
        }
        let a = self.active.take().unwrap();
        let plan = std::mem::take(&mut self.plan);
        if let Ok(bytes) = result {
            if bytes > 0 && bytes >= a.sample.prefix + a.sample.buffered && bytes <= a.media.limit {
                if a.purpose == Purpose::Next && plan.end_ms.is_some() {
                    self.admitted_later = plan.later;
                }
                return vec![Effect::Ready(id, a.purpose, bytes)];
            }
        }
        self.admitted_later = None;
        vec![Effect::Failed(id, a.purpose)]
    }

    fn schedule(&mut self) -> Vec<Effect> {
        if self.gate.is_some() || self.cancelling.is_some() {
            return vec![];
        }
        let Some((media, purpose)) = self.plan.first() else {
            return self.cancel();
        };
        let fits = media.limit > 0
            && media
                .limit
                .checked_add(media.assembly)
                .is_some_and(|n| n <= self.plan.available);
        if let Some(a) = self.active.as_mut() {
            if !fits || media != a.media {
                return self.cancel();
            }
            if purpose == Purpose::Later
                && (self.plan.end_ms.is_none() || a.purpose != Purpose::Later)
            {
                self.plan.later = None;
                return self.cancel();
            }
            a.purpose = purpose;
            return vec![];
        }
        if !fits {
            self.plan = Plan::default();
            return match purpose {
                Purpose::Target(_) => vec![Effect::InsufficientRam(media.object)],
                _ => vec![],
            };
        }
        if purpose == Purpose::Later
            && (self.admitted_later != Some(media) || self.plan.end_ms.is_none())
        {
            return vec![];
        }
        self.admitted_later = None;
        self.generation += 1;
        let id = TransferId {
            object: media.object,
            generation: self.generation,
        };
        self.active = Some(Attempt {
            id,
            purpose,
            media,
            rate: None,
            accepted: 0,
            rate_since_ms: self.now,
            advanced_ms: self.now,
            sample: Sample::default(),
        });
        vec![Effect::Start(id, media, purpose)]
    }

    /// Validate a Start against the live reservation, including both bounds.
    /// Promotion may have changed the purpose without replacing the attempt.
    pub fn reservation(&self) -> Option<(TransferId, Media)> {
        self.active.as_ref().map(|a| (a.id, a.media))
    }

    /// Explicit diagnostic snapshot. Neither admission nor routing calls it.
    pub fn forecast(&self) -> Option<Forecast> {
        let a = self.active.as_ref()?;
        let idle_ms = self.now - a.advanced_ms;
        let stalled = idle_ms >= self.stall_ms;
        let eta_ms = estimate_ms(a.media.limit - a.sample.prefix, a.rate);
        let on_time = self.plan.end_ms.and_then(|end| {
            if stalled || self.now >= end || eta_ms.is_some_and(|eta| eta > end - self.now) {
                Some(false)
            } else if a.sample.first_missing.is_some() && a.sample.buffered > 0 {
                // A hole ahead of buffered parts prevents a positive prediction.
                None
            } else {
                eta_ms.map(|_| true)
            }
        });
        Some(Forecast {
            id: a.id,
            purpose: a.purpose,
            sample: a.sample,
            idle_ms,
            stalled,
            bytes_per_second: a.rate,
            eta_ms,
            on_time,
        })
    }

    /// Replace the previous timer. No recurring scan and no timer while draining.
    pub fn next_wake_ms(&self) -> Option<u64> {
        self.stall_deadline_ms().filter(|&at| at > self.now)
    }

    pub fn stall_deadline_ms(&self) -> Option<u64> {
        self.active.as_ref()?.advanced_ms.checked_add(self.stall_ms)
    }
}

#[test]
fn receiving_and_scheduling_never_estimate_delivery() {
    let mut s = Scheduler::new(300);
    let media = Media {
        object: ObjectId(1),
        limit: 1000,
        assembly: 0,
    };
    let later = Media {
        object: ObjectId(2),
        ..media
    };
    let plan = Plan {
        next: Some(media),
        later: Some(later),
        available: 1000,
        end_ms: Some(1),
        ..Default::default()
    };
    ESTIMATES.with(|n| n.set(0));
    s.apply(0, Event::PlanChanged(plan));
    let (id, _) = s.reservation().unwrap();
    for prefix in 1..=1000 {
        s.apply(
            prefix,
            Event::Progress(
                id,
                Sample {
                    prefix,
                    ..Default::default()
                },
            ),
        );
        assert_eq!(s.next_wake_ms(), Some(prefix + 300));
    }
    s.apply(1000, Event::Finished(id, Ok(1000)));
    s.apply(1001, Event::PlanChanged(Plan { next: None, ..plan }));
    assert_eq!(s.reservation().unwrap().1, later);
    ESTIMATES.with(|n| assert_eq!(n.get(), 0));
    assert!(s.forecast().is_some());
    ESTIMATES.with(|n| assert_eq!(n.get(), 1));
}
