//! Run one admitted scheduler effect on an I/O runtime. The owner supplies
//! live link state and cancels on preemption, drain or grant revocation.
//! Do not drop the future: await retirement and account for its receipt.
use crate::{
    routing::{Admission, Request},
    CancellationToken, Error, Event, Prefix, Source, Worker,
};
use playback_session::{route_policy as p, source::MediaRoute, transfer as t};
use std::{sync::Arc, time::Duration};
use tokio::{sync::watch, time::Instant};

pub struct Dispatch<'a> {
    pub start: t::Effect,
    pub source: Source<'a>,
    /// Last instant to dispatch this offer. Also bounds the receive unless
    /// the caller supplied the provider's deadline via a checkpoint.
    pub expires: Instant,
    pub cancel: &'a CancellationToken,
    pub online: watch::Receiver<bool>,
    /// Per-job channel for the first takeover of this same authorized object.
    /// Use the cancellation token instead for revocation or a different object.
    pub promote: Option<watch::Receiver<Option<t::Selection>>>,
    pub mode: p::Mode,
    pub limits: p::Limits,
}

pub struct Complete {
    pub id: t::TransferId,
    pub purpose: t::Purpose,
    pub parts: Vec<Vec<u8>>,
}

/// Keep this account-scoped owner across requests, including route changes.
#[derive(Default)]
pub struct Routes {
    gate: Arc<Admission>,
    direct: Option<Worker>,
    warp: Option<Worker>,
}

impl Routes {
    pub fn new(direct: bool, warp: Option<&str>) -> Result<Self, Error> {
        Ok(Self {
            direct: direct.then(|| Worker::new("direct", None)).transpose()?,
            warp: warp
                .map(|proxy| Worker::new("warp_fixed", Some(proxy)))
                .transpose()?,
            ..Self::default()
        })
    }

    /// Change the media GET ceiling between transfers. Keep the existing
    /// clients, provider hold and the same three-slot assembly reservation.
    pub fn set_dash_width(&mut self, width: usize) -> Result<(), Error> {
        if !matches!(width, 3 | 4 | 6) {
            return Err(Error::Source);
        }
        for worker in self.direct.iter_mut().chain(self.warp.iter_mut()) {
            worker.dash_width = width;
        }
        Ok(())
    }

    #[cfg(test)]
    pub(crate) fn for_test(direct: Option<Worker>, warp: Option<Worker>) -> Self {
        Self {
            direct,
            warp,
            ..Self::default()
        }
    }

    #[cfg(test)]
    pub(crate) fn admission(&self) -> &Admission {
        &self.gate
    }

    pub fn now_ms(&self) -> u64 {
        self.gate.now_ms()
    }

    pub async fn download(
        &mut self,
        scheduler: &mut t::Scheduler,
        job: Dispatch<'_>,
        observe: impl Fn(Event) + Sync,
    ) -> Result<Complete, p::Failure> {
        self.download_checked(scheduler, job, observe, None).await
    }

    pub async fn download_checked(
        &mut self,
        scheduler: &mut t::Scheduler,
        mut job: Dispatch<'_>,
        observe: impl Fn(Event) + Sync,
        checkpoint: Option<crate::Checkpoint<'_>>,
    ) -> Result<Complete, p::Failure> {
        let t::Effect::Start(id, media, _) = job.start else {
            return Err(p::Failure::Fatal);
        };
        if scheduler.reservation() != Some((id, media)) {
            return Err(p::Failure::Cancelled);
        }
        let mut result = self
            .run(scheduler, &mut job, id, media, &observe, checkpoint)
            .await;
        // A takeover can arrive during the last synchronous body callback.
        claim(&mut job.promote, scheduler, media, self.now_ms());
        // Preserve a terminal authorization receipt despite a racing cancel.
        if job.cancel.is_cancelled() && !matches!(result, Err(p::Failure::RefreshSource)) {
            result = Err(p::Failure::Cancelled);
        }
        let n = result
            .as_ref()
            .map(|v| v.iter().map(|b| b.len() as u64).sum::<u64>())
            .map_err(|_| ());
        let receipts = scheduler.apply(self.now_ms(), t::Event::Finished(id, n));
        let parts = result?;
        match receipts.as_slice() {
            [t::Effect::Ready(actual, purpose, _)] if *actual == id => Ok(Complete {
                id,
                purpose: *purpose,
                parts,
            }),
            _ => Err(p::Failure::Cancelled),
        }
    }

    async fn run(
        &self,
        scheduler: &mut t::Scheduler,
        job: &mut Dispatch<'_>,
        id: t::TransferId,
        media: t::Media,
        observe: &(impl Fn(Event) + Sync),
        mut checkpoint: Option<crate::Checkpoint<'_>>,
    ) -> Result<Vec<Vec<u8>>, p::Failure> {
        // DASH may stage more than three small parts, but lookahead must fit
        // this same assembly reservation even for unknown-length bodies.
        if let Source::Dash(plan) = job.source {
            let slots = plan.timeline.len().clamp(1, crate::dash::WINDOW) as u64;
            if media.assembly < media.limit.min(slots * crate::dash::MAX_PART_BYTES) {
                return Err(p::Failure::Fatal);
            }
        }
        let receive_expires = crate::receive_expiry(job.expires, checkpoint);
        if receive_expires.is_none()
            && (!matches!(job.mode, p::Mode::Fixed(_)) || job.limits.max_retries != 0)
        {
            return Err(p::Failure::Fatal);
        }
        let enabled = p::Enabled {
            direct: self.direct.is_some(),
            warp: self.warp.is_some(),
        };
        let mut policy =
            p::Policy::new(id, job.mode, enabled, job.limits).ok_or(p::Failure::Unavailable)?;
        let mut prefix = Prefix::default();
        let mut output = None;
        claim(&mut job.promote, scheduler, media, self.now_ms());
        let mut effect = policy.apply(
            self.now_ms(),
            p::Event::Online(*job.online.borrow_and_update()),
        );
        loop {
            if matches!(
                effect,
                Some(p::Effect::Finished(Err(p::Failure::RefreshSource)))
            ) {
                return Err(p::Failure::RefreshSource);
            }
            if job.cancel.is_cancelled() {
                return Err(p::Failure::Cancelled);
            }
            let now = Instant::now();
            if receive_expires.is_some_and(|at| now >= at)
                || (now >= job.expires && !matches!(effect, Some(p::Effect::Finished(_))))
            {
                return Err(p::Failure::RefreshSource);
            }
            let (attempt, route) = match effect.take() {
                Some(p::Effect::Finished(result)) => {
                    result?;
                    return output.ok_or(p::Failure::Fatal);
                }
                Some(p::Effect::Receive(a, r)) => (a, r),
                Some(p::Effect::Stop(_)) => return Err(p::Failure::Fatal),
                None => {
                    let event = tokio::select! {
                        biased;
                        _=job.cancel.cancelled()=>return Err(p::Failure::Cancelled),
                        _=tokio::time::sleep_until(job.expires)=>return Err(p::Failure::RefreshSource),
                        _=promotion(&mut job.promote)=>{
                            claim(&mut job.promote,scheduler,media,self.now_ms());
                            continue;
                        }
                        link=job.online.changed()=>{
                            link.map_err(|_|p::Failure::Cancelled)?;
                            p::Event::Online(*job.online.borrow_and_update())
                        }
                        _=wait_until(self.now_ms(),policy.next_wake_ms())=>p::Event::Wake,
                    };
                    effect = policy.apply(self.now_ms(), event);
                    continue;
                }
            };
            let worker = match route {
                MediaRoute::Direct => &self.direct,
                MediaRoute::Warp => &self.warp,
            }
            .as_ref()
            .ok_or(p::Failure::Unavailable)?;
            let request = Request {
                source: job.source,
                limit: media.limit,
                expires: job.expires,
                cancel: job.cancel,
            };
            // A new attempt can only count useful bytes beyond a verified prefix.
            let mut state = Progress::new(job.source, prefix.bytes());
            if !scheduler
                .apply(self.now_ms(), t::Event::Baseline(id, state.sample.prefix))
                .is_empty()
            {
                return Err(p::Failure::Cancelled);
            }
            scheduler.apply(self.now_ms(), t::Event::Receiving(id));
            let (updates, mut changes) = watch::channel(state);
            let on_event = |e| {
                observe(e);
                updates.send_modify(|s| s.record(e));
            };
            let outcome = {
                let transfer =
                    self.gate
                        .receive_checked(worker, request, &mut prefix, on_event, checkpoint);
                if let Some(cp) = &mut checkpoint {
                    cp.initialization = None;
                }
                tokio::pin!(transfer);
                loop {
                    let now = self.now_ms();
                    if state.reset && !scheduler.apply(now, t::Event::Baseline(id, 0)).is_empty() {
                        return Err(p::Failure::Cancelled);
                    }
                    if !scheduler
                        .apply(now, t::Event::Progress(id, state.sample))
                        .is_empty()
                    {
                        return Err(p::Failure::Cancelled);
                    }
                    if let Some(bytes) = state.accepted.take() {
                        if !scheduler
                            .apply(now, t::Event::Accepted(id, bytes))
                            .is_empty()
                        {
                            return Err(p::Failure::Cancelled);
                        }
                    }
                    let wake = scheduler
                        .stall_deadline_ms()
                        .and_then(|at| policy.stall_deadline(at));
                    state.reset = false;
                    tokio::select! {
                        biased;
                        _=job.cancel.cancelled()=>return Err(p::Failure::Cancelled),
                        _=crate::wait_for_expiry(receive_expires)=>return Err(p::Failure::RefreshSource),
                        _=promotion(&mut job.promote)=>{
                            claim(&mut job.promote,scheduler,media,self.now_ms());
                            continue;
                        }
                        link=job.online.changed()=>{
                            link.map_err(|_|p::Failure::Cancelled)?;
                            let online=*job.online.borrow_and_update();
                            if matches!(policy.apply(self.now_ms(),p::Event::Online(online)),Some(p::Effect::Stop(_))){
                                break p::Outcome::Transient;
                            }
                        }
                        result=&mut transfer=>{
                            // Restart and completion may coalesce into the same poll.
                            // A replacement can be shorter than the old prefix.
                            if changes.borrow().reset && !scheduler.apply(self.now_ms(), t::Event::Baseline(id,0)).is_empty(){
                                return Err(p::Failure::Cancelled);
                            }
                            break match result{
                                Ok(data)=>{ output=Some(data); p::Outcome::Complete },
                                Err(Error::Cancelled)=>return Err(p::Failure::Cancelled),
                                Err(Error::Network | Error::Route)=>p::Outcome::Unavailable,
                                // DASH discards the interrupted part and checks initialization
                                // again before skipping the saved contiguous media prefix.
                                Err(Error::BodyInterrupted) if matches!(job.source, Source::Dash(_))
                                    || changes.borrow().can_resume()=>p::Outcome::Transient,
                                Err(e)=>self.gate.classify(self.now_ms(),&e)
                            };
                        }
                        _=changes.changed()=>{
                            state=*changes.borrow_and_update();
                            updates.send_if_modified(|s| {s.reset=false;s.accepted=None;false});
                        }
                        _=wait_until(now,wake)=>{
                            if let Some(p::Effect::Stop(_))=policy.apply(self.now_ms(),p::Event::Stalled(attempt)) {
                                break p::Outcome::Unavailable;
                            }
                        }
                    }
                }
            };
            // The pinned HTTP future and its ordered assembly futures have now
            // been dropped. Only the verified prefix can outlive them.
            effect = policy.apply(self.now_ms(), p::Event::Exited(attempt, outcome));
        }
    }
}

#[derive(Clone, Copy)]
struct Progress {
    sample: t::Sample,
    candidate: Option<p::Probe>,
    accepted: Option<u64>,
    first: Option<u64>,
    file_advanced: bool,
    reset: bool,
}

impl Progress {
    fn new(source: Source<'_>, prefix: u64) -> Self {
        let first_missing = match source {
            Source::Dash(plan) => Some(plan.start),
            _ => None,
        };
        Self {
            sample: t::Sample {
                prefix,
                first_missing,
                buffered: 0,
            },
            candidate: None,
            accepted: None,
            first: first_missing,
            file_advanced: false,
            reset: false,
        }
    }
    // Do not retry malformed headers or a stale hint emitted at dispatch.
    // A fresh strong range after body progress means the framing, requested
    // offset and validator were accepted before this transport interruption.
    fn can_resume(&self) -> bool {
        self.file_advanced && matches!(self.candidate, Some(p::Probe::StrongRange { .. }))
    }
    fn record(&mut self, e: Event) {
        match e {
            Event::Candidate(hint) => {
                if let Some(p::Probe::NextPiece { sequence, .. }) = hint {
                    self.sample.first_missing = Some(sequence);
                }
                self.candidate = hint;
            }
            Event::Restart { .. } => {
                self.reset = true;
                self.accepted = None;
                self.file_advanced = false;
                self.sample.prefix = 0;
                self.sample.first_missing = self.first;
                self.sample.buffered = 0;
                self.candidate = None;
            }
            Event::Received {
                sequence: Some(sequence),
                offset,
                bytes,
                ..
            } => {
                if self.sample.first_missing == Some(sequence) {
                    self.accepted = Some(
                        self.sample
                            .prefix
                            .saturating_add(offset)
                            .saturating_add(bytes),
                    );
                }
                self.sample.buffered = self.sample.buffered.saturating_add(bytes);
            }
            Event::Received { offset, bytes, .. } if self.first.is_some() => {
                // Initialization is necessary too. The scheduler ignores
                // its replay on resume, even with a retained media prefix.
                self.accepted = Some(offset.saturating_add(bytes));
            }
            Event::Received { .. } => self.file_advanced = true,
            Event::Contiguous { bytes, sequence } => {
                self.candidate = None;
                self.sample.buffered = self
                    .sample
                    .buffered
                    .saturating_sub(bytes.saturating_sub(self.sample.prefix));
                self.sample.prefix = bytes;
                if let Some(n) = sequence {
                    self.sample.first_missing = n.checked_add(1);
                }
            }
        }
    }
}

async fn wait_until(now: u64, wake: Option<u64>) {
    match wake
        .and_then(|at| Instant::now().checked_add(Duration::from_millis(at.saturating_sub(now))))
    {
        Some(at) => tokio::time::sleep_until(at).await,
        None => std::future::pending().await,
    }
}

type Takeover = Option<watch::Receiver<Option<t::Selection>>>;

async fn promotion(channel: &mut Takeover) {
    match channel {
        Some(rx) => {
            let _ = rx.changed().await;
        }
        None => std::future::pending().await,
    }
}

fn claim(channel: &mut Takeover, scheduler: &mut t::Scheduler, media: t::Media, now: u64) {
    let Some(rx) = channel else {
        return;
    };
    let closed = rx.has_changed().is_err();
    let selection = *rx.borrow_and_update();
    if let Some(origin) = selection {
        // A single owner holds the unchanged reservation for this entire job.
        // A retired job cannot be promoted.
        if scheduler.reservation().is_some() {
            let plan = t::Plan {
                target: Some((media, origin)),
                available: media.limit + media.assembly,
                ..Default::default()
            };
            let effects = scheduler.apply(now, t::Event::PlanChanged(plan));
            debug_assert!(effects.is_empty());
        }
        *channel = None;
    } else if closed {
        *channel = None;
    }
}
