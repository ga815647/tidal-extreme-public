use crate::*;
use std::collections::HashSet;
use Outcome::*;

/// Advance only by ordered commands and worker completions. No polling or I/O.
#[derive(Default)]
pub struct Session {
    state: Snapshot,
    stop_on_selection: bool,
    natural_seen: Option<HashSet<Row>>,
    requests: u64,
    objects: u64,
    generations: u64,
    revisions: u64,
    /// Only a stop initiated for a live handoff may report device loss to its
    /// successor. Owner stop or relogin revokes this association immediately.
    handoff: Option<Binding>,
}

impl Session {
    /// Interactive playback releases the previous output on valid selection.
    /// The original constructor keeps the wait-for-source ABI for older hosts.
    pub fn interactive() -> Self {
        Self {
            stop_on_selection: true,
            ..Self::default()
        }
    }

    pub fn snapshot(&self) -> Snapshot {
        self.state.clone()
    }

    pub fn can_load(&self, binding: Binding) -> bool {
        self.output_is(binding, Phase::Loading)
            && self.pending_is(binding.request_id, Stage::Loading)
    }

    pub fn apply(&mut self, input: Input) -> Transition {
        let mut work = Vec::new();
        let outcome = self.step(input, &mut work);
        Transition {
            version: API_VERSION,
            outcome,
            snapshot: self.snapshot(),
            work,
        }
    }

    fn step(&mut self, input: Input, work: &mut Vec<Work>) -> Outcome {
        use Input::*;
        match input {
            Play(tracks, cursor) => {
                if self.has_disabled(&tracks) {
                    return Conflict;
                }
                let Some(queue) = Queue::new(tracks, cursor, QueueVersion(self.revisions + 1))
                else {
                    return Conflict;
                };
                self.revisions += 1;
                self.select(queue, work);
            }
            Restore {
                tracks,
                cursor,
                repeat,
                shuffled,
                position_us,
                visible_order,
                playable,
            } => {
                if playable.is_none() && self.has_disabled(&tracks) {
                    return Conflict;
                }
                let version = QueueVersion(self.revisions + 1);
                let Some(queue) =
                    Queue::restore(tracks, cursor, version, shuffled, visible_order, playable)
                else {
                    return Conflict;
                };
                self.revisions += 1;
                self.select(queue, work);
                let pending = self.state.pending.as_mut().unwrap();
                pending.restore_repeat = Some(repeat);
                pending.position_us = position_us;
            }
            Jump(key, index) => {
                let Some(queue) = self.guarded(key).and_then(|q| q.at(index)) else {
                    return Conflict;
                };
                self.select(queue, work);
            }
            LegacyJump(key, index) => {
                let Some(queue) = self.state.queue.as_ref() else {
                    return Conflict;
                };
                if queue.key().version != key.version || key.cursor >= queue.rows().len() {
                    return Conflict;
                }
                return self.step(Jump(queue.key(), index), work);
            }

            Next(target) => return self.transport(Target::Output(target), Command::Next, work),
            Previous(target) => {
                return self.transport(Target::Output(target), Command::Previous, work)
            }
            Transport(target, command) => return self.transport(target, command, work),
            Controlled(binding, frame) => {
                let Some(output) = self.state.output.as_mut().filter(|o| o.binding == binding)
                else {
                    return Ignored;
                };
                let Phase::Controlling {
                    command,
                    was_paused,
                } = output.phase
                else {
                    return Ignored;
                };
                if output.pcm.is_some_and(|p| frame > p.frames)
                    || (!matches!(command, Command::Seek(_)) && frame < output.completed_frames)
                {
                    return self.step(OutputFailed(binding), work);
                }
                output.completed_frames = frame;
                output.phase = match command {
                    Command::Pause => Phase::Paused,
                    Command::Seek(_) if was_paused => Phase::Paused,
                    _ => Phase::Loaded,
                };
            }
            Replace(key, tracks, cursor) => {
                if self.guarded(key).is_none() {
                    return Conflict;
                }
                return self.step(Play(tracks, cursor), work);
            }
            Append(key, tracks) => {
                return self.edit(key, Edit::Add(tracks, None, Placement::End), work)
            }
            AppendFlags(key, tracks, flags) => {
                return self.edit(key, Edit::Add(tracks, Some(flags), Placement::End), work)
            }
            InsertNext(key, tracks, flags) => {
                // A same-order handoff can also invalidate a position
                // chosen relative to the currently committed cursor.
                if self.state.pending.is_some() {
                    return Conflict;
                }
                return self.edit(key, Edit::Add(tracks, Some(flags), Placement::Next), work)
            }
            Reorder(key, src, dst) => return self.edit(key, Edit::Move(src, dst), work),
            Remove(key, index) => return self.edit(key, Edit::Remove(index), work),
            Shuffle(key, order) => return self.edit(key, Edit::Shuffle(order), work),
            SetRepeat(mode) => {
                if self
                    .state
                    .pending
                    .as_ref()
                    .is_some_and(|p| p.restore_repeat.is_some())
                {
                    return Conflict;
                }
                if mode != self.state.repeat {
                    self.drop_prefetch(work);
                    self.revisions += 1;
                    if let Some(queue) = self.state.queue.as_mut() {
                        let previous = queue.key().version;
                        let version = QueueVersion(self.revisions);
                        queue.revise(version);
                        if let Some(p) = self
                            .state
                            .pending
                            .as_mut()
                            .filter(|p| p.proposed.key().version == previous)
                        {
                            p.proposed.revise(version);
                        }
                    }
                    self.state.repeat = mode;
                }
            }
            Prefetch(target) => {
                if !self.active(target) {
                    return Conflict;
                }
                if self.state.pending.is_some()
                    || self.state.prefetch.is_some()
                    || self.state.error.is_some()
                {
                    return Ignored;
                }
                let Some(queue) = self.state.queue.as_ref().unwrap().next(self.state.repeat) else {
                    return Ignored;
                };
                self.state.prefetch = Some(self.fetch(queue.current(), work));
            }
            Relogin => {
                self.step(Stop, work);
                self.state.queue = None;
                self.state.repeat = Repeat::Off;
            }
            Stop => {
                self.natural_seen = None;
                self.state.last_skip = None;
                self.handoff = None;
                self.cancel(work);
                self.drop_prefetch(work);
                self.stop_output(work);
                self.state.error = None;
            }
            PrefetchDeferred(id) => {
                let Some(pre) = self.state.prefetch.filter(|p| p.object == id && !p.ready) else {
                    return Ignored;
                };
                self.drop_prefetch(work);
                // A -> B -> C. Only B can trigger this once, and only while A
                // is playing. Don't walk a failed catalogue or wrap back to A.
                if self.state.pending.is_none()
                    && self.state.error.is_none()
                    && self.state.output.is_some_and(|o| self.active(o.binding))
                    && self.state.repeat != Repeat::One
                {
                    let queue = self.state.queue.as_ref().unwrap();
                    let current = queue.current().track_id;
                    let spare = queue
                        .next(self.state.repeat)
                        .filter(|q| q.current() == pre.row)
                        .and_then(|q| q.next(self.state.repeat))
                        .map(|q| q.current());
                    if let Some(row) =
                        spare.filter(|r| r.track_id != current && r.track_id != pre.row.track_id)
                    {
                        self.state.prefetch = Some(self.fetch(row, work));
                    }
                }
            }
            Downloaded(id) | DownloadFailed(id) => {
                let success = matches!(input, Downloaded(_));
                if let Some(pre) = self
                    .state
                    .prefetch
                    .as_mut()
                    .filter(|pre| pre.object == id && !pre.ready)
                {
                    if success {
                        pre.ready = true;
                    } else {
                        self.drop_prefetch(work);
                    }
                } else if self
                    .state
                    .pending
                    .as_ref()
                    .is_some_and(|p| p.object == id && p.stage == Stage::Downloading)
                {
                    self.drop_prefetch(work);
                    if success {
                        self.prepare(work);
                    } else {
                        self.fail(Reason::Download, work);
                    }
                } else {
                    return Ignored;
                }
            }
            SourceFailed(id) => {
                if !self.pending_is(id, Stage::Downloading) {
                    return Ignored;
                }
                self.drop_prefetch(work);
                self.fail(Reason::Source, work);
            }
            CapacityFailed(id) | NoLossless(id) | RouteFailed(id) | TrackUnavailable(id)
            | InvalidRecording(id) => {
                let reason = match input {
                    CapacityFailed(_) => Reason::Capacity,
                    NoLossless(_) => Reason::NoLossless,
                    RouteFailed(_) => Reason::Download,
                    TrackUnavailable(_) => Reason::Source,
                    InvalidRecording(_) => Reason::Decode,
                    _ => unreachable!(),
                };
                let eligible = match reason {
                    Reason::NoLossless => self.pending_is(id, Stage::Downloading),
                    _ => {
                        self.pending_is(id, Stage::Downloading)
                            || self.pending_is(id, Stage::Decoding)
                    }
                };
                if !eligible {
                    return Ignored;
                }
                let pending = self.state.pending.as_ref().unwrap();
                let autoplay = pending.autoplay;
                let mut visited = self.natural_seen.take();
                let next = visited.as_mut().and_then(|seen| {
                    let queue = &pending.proposed;
                    seen.insert(queue.current());
                    let len = queue.rows().len();
                    for offset in 1..len {
                        let index = queue.key().cursor + offset;
                        if self.state.repeat == Repeat::One
                            || (index >= len && self.state.repeat != Repeat::All)
                        {
                            break;
                        }
                        let row = queue.rows()[index % len];
                        if queue.playable(row.track_id) && !seen.contains(&row) {
                            return queue.at(index % len);
                        }
                    }
                    None
                });
                self.fail(reason, work);
                if let Some(queue) = next {
                    let skipped = self.state.error;
                    self.select(queue, work);
                    self.state.pending.as_mut().unwrap().autoplay = autoplay;
                    self.state.last_skip = skipped;
                    self.natural_seen = visited;
                } else {
                    self.drop_prefetch(work);
                }
            }
            Decoded(id) | PcmReady(id, _) | DecodeFailed(id) => {
                if !self.pending_is(id, Stage::Decoding) {
                    return Ignored;
                }
                let pcm = match input {
                    PcmReady(_, pcm) => Some(pcm),
                    _ => None,
                };
                let pending = self.state.pending.as_mut().unwrap();
                let start = match pcm {
                    Some(p) if p.sample_rate > 0 => {
                        // Round once using the actual PCM rate. Widen first:
                        // untrusted microseconds can occupy the entire u64.
                        let frame = (u128::from(pending.position_us) * u128::from(p.sample_rate)
                            + 500_000)
                            / 1_000_000;
                        (frame < u128::from(p.frames)).then_some(frame as u64)
                    }
                    None if matches!(input, Decoded(_)) && pending.restore_repeat.is_none() => {
                        Some(0)
                    }
                    _ => None,
                };
                let Some(start_frame) = start else {
                    self.fail(Reason::Decode, work);
                    return Applied;
                };
                self.generations += 1;
                let binding = Binding {
                    request_id: id,
                    generation: Generation(self.generations),
                };
                pending.stage = Stage::Loading;
                pending.start_frame = start_frame;
                self.state.output = Some(Output {
                    binding,
                    phase: Phase::Loading,
                    completed_frames: 0,
                    pcm,
                });
                work.push(if pending.autoplay {
                    Work::Load(binding)
                } else {
                    Work::LoadPaused(binding)
                });
            }
            Loaded(binding) | LoadedAtRate(binding, _) => {
                if !self.can_load(binding) {
                    return Ignored;
                }
                match (self.state.output.unwrap().pcm, input) {
                    (Some(pcm), LoadedAtRate(_, actual)) if pcm.sample_rate == actual => {}
                    (None, Loaded(_)) => {}
                    (_, LoadedAtRate(_, _)) => {
                        self.fail(Reason::Output, work);
                        return Applied;
                    }
                    _ => return Ignored,
                }
                self.natural_seen = None;
                let pending = self.state.pending.take().unwrap();
                let output = self.state.output.as_mut().unwrap();
                output.completed_frames = pending.start_frame;
                output.phase = if pending.autoplay {
                    Phase::Loaded
                } else {
                    Phase::Paused
                };
                if let Some(repeat) = pending.restore_repeat {
                    self.state.repeat = repeat;
                }
                self.state.queue = Some(pending.proposed);
            }
            Frames(binding, completed) => {
                if !self.active(binding) {
                    return Ignored;
                }
                let output = self.state.output.as_mut().unwrap();
                if completed <= output.completed_frames
                    || output.pcm.is_some_and(|p| completed > p.frames)
                {
                    return Ignored;
                }
                output.phase = Phase::Playing;
                output.completed_frames = completed;
            }
            DeviceLost(binding) => {
                if self.can_load(binding)
                    || (self.handoff == Some(binding) && self.state.pending.is_some())
                {
                    self.fail(Reason::DeviceLost, work);
                } else if self.bound(binding) {
                    self.cancel(work);
                    self.drop_prefetch(work);
                    self.state.error = Some(Failure {
                        request_id: binding.request_id,
                        row: self.state.queue.as_ref().unwrap().current(),
                        reason: Reason::DeviceLost,
                        rejected_load: None,
                    });
                    self.stop_output(work);
                } else {
                    return Ignored;
                }
            }
            OutputFailed(binding) => {
                if self.can_load(binding) {
                    self.fail(Reason::Output, work);
                } else if self.bound(binding) {
                    if self.state.pending.is_none() && self.state.error.is_none() {
                        self.state.error = Some(Failure {
                            request_id: binding.request_id,
                            row: self.state.queue.as_ref().unwrap().current(),
                            reason: Reason::Output,
                            rejected_load: None,
                        });
                    }
                    self.drop_prefetch(work);
                    self.stop_output(work);
                } else {
                    return Ignored;
                }
            }
            Stopped(binding) => {
                if !self.output_is(binding, Phase::Stopping) {
                    return Ignored;
                }
                self.handoff = None;
                self.state.output = None;
                if self
                    .state
                    .pending
                    .as_ref()
                    .is_some_and(|p| p.stage == Stage::WaitingForStop)
                {
                    self.prepare(work);
                }
            }
            Ended(binding) | WatchdogEnd(binding) => {
                // A verified last OUT may precede the first progress report.
                if !self.active(binding) {
                    return Ignored;
                }
                self.state.output = None;
                if self.state.pending.is_none() && self.state.error.is_none() {
                    if let Some(queue) = self.state.queue.as_ref().unwrap().next(self.state.repeat)
                    {
                        // Retain only an already complete C. B always gets its
                        // own selected lookup first, even after a 403. Never
                        // wait for a speculative transfer at the boundary.
                        let spare = if self
                            .state
                            .prefetch
                            .is_some_and(|p| p.ready && p.row != queue.current())
                        {
                            self.state.prefetch.take()
                        } else {
                            None
                        };
                        self.select(queue, work);
                        self.state.prefetch = spare;
                        self.natural_seen = Some(HashSet::new());
                    }
                }
            }
        }
        Applied
    }

    pub fn can_control(&self, binding: Binding) -> bool {
        self.state
            .output
            .is_some_and(|o| o.binding == binding && matches!(o.phase, Phase::Controlling { .. }))
    }

    fn transport(&mut self, target: Target, command: Command, work: &mut Vec<Work>) -> Outcome {
        use Command::*;
        let mut rejected = None;
        let valid = match target {
            Target::Output(b) => {
                self.active(b)
                    || self.output_is(b, Phase::Paused)
                    || (command == Stop && self.can_control(b))
            }
            Target::Pending(id) => self
                .state
                .pending
                .as_ref()
                .is_some_and(|p| p.request_id == id),
            Target::Rejected(id) => {
                let Some(failure) = self.state.error.filter(|e| e.request_id == id) else {
                    return Conflict;
                };
                let Some(key) = failure.rejected_load else {
                    return Conflict;
                };
                rejected = self
                    .state
                    .queue
                    .as_ref()
                    .filter(|q| q.key().version == key.version)
                    .and_then(|q| q.at(key.cursor))
                    .filter(|q| q.current() == failure.row);
                matches!(command, Next | Previous) && rejected.is_some()
            }
        };
        if !valid {
            return Conflict;
        }
        match command {
            Stop => return self.step(Input::Stop, work),
            Next | Previous => {
                // Navigation within a pending restore keeps the new order's
                // mode and pause intent, but never another row's seek offset.
                let restore = self
                    .state
                    .pending
                    .as_ref()
                    .and_then(|p| p.restore_repeat.map(|repeat| (repeat, p.autoplay)));
                let queue = self
                    .state
                    .pending
                    .as_ref()
                    .map(|p| &p.proposed)
                    .or(rejected.as_ref())
                    .or(self.state.queue.as_ref())
                    .unwrap();
                let dest = if command == Next {
                    queue.next(restore.map_or(self.state.repeat, |(repeat, _)| repeat))
                } else {
                    queue.previous()
                };
                let Some(dest) = dest else { return Ignored };
                if self.state.pending.is_some() && queue.key() == dest.key() {
                    return Ignored;
                }
                self.select(dest, work);
                if let Some((repeat, autoplay)) = restore {
                    let pending = self.state.pending.as_mut().unwrap();
                    pending.restore_repeat = Some(repeat);
                    pending.autoplay = autoplay;
                }
            }
            Pause | Resume | Seek(_) => {
                if let Some(pending) = self.state.pending.as_mut() {
                    // A dispatched load already owns its start mode. The caller
                    // must read back and target the output after its receipt.
                    if matches!(command, Seek(_)) || pending.stage == Stage::Loading {
                        return Conflict;
                    }
                    pending.autoplay = command == Resume;
                    // A resume during handoff arms B only. Repeated pause also
                    // changes B's intent, even when A needs no physical control.
                    if matches!(target, Target::Pending(_))
                        || command == Resume
                        || self.state.output.is_some_and(|o| o.phase == Phase::Paused)
                    {
                        return Applied;
                    }
                }
                let output = self.state.output.as_mut().unwrap();
                if let Seek(frame) = command {
                    if output.pcm.is_some_and(|p| frame > p.frames) {
                        return Conflict;
                    }
                }
                let was_paused = output.phase == Phase::Paused;
                if (command == Pause && was_paused) || (command == Resume && !was_paused) {
                    return Ignored;
                }
                let previous = output.binding;
                self.generations += 1;
                output.binding.generation = Generation(self.generations);
                output.phase = Phase::Controlling {
                    command,
                    was_paused,
                };
                work.push(Work::Control(previous, output.binding, command));
            }
        }
        Applied
    }

    fn edit(&mut self, key: QueueKey, edit: Edit, work: &mut Vec<Work>) -> Outcome {
        let Some(queue) = self.guarded(key) else {
            return Conflict;
        };
        let pending = self.state.pending.as_ref().map(|p| &p.proposed);
        // Editing a different, soon-to-be-replaced queue would lose the edit.
        if pending.is_some_and(|q| q.key().version != key.version) {
            return Conflict;
        }
        if let Edit::Move(src, dst) = edit {
            if src == dst && src > key.cursor && src < queue.rows().len() {
                return Ignored;
            }
        }
        let queue = queue.clone();
        let prefetch = self
            .state
            .prefetch
            .filter(|_| matches!(edit, Edit::Add(..) | Edit::Move(..)))
            .map(|pre| (pre.row, self.state.repeat));
        let Some(change) = queue.edit(
            edit,
            QueueVersion(self.revisions + 1),
            pending.map(Queue::current),
            prefetch,
            self.natural_seen.as_mut(),
        ) else {
            return Conflict;
        };
        self.revisions += 1;
        if let (Some(pre), Some(row)) = (&mut self.state.prefetch, change.prefetch) {
            pre.row = row;
        } else {
            self.drop_prefetch(work);
        }
        if change.removed_current {
            self.step(Input::Stop, work);
        } else if let Some(proposed) = change.pending {
            let p = self.state.pending.as_mut().unwrap();
            p.occurrence = proposed.current().occurrence;
            p.proposed = proposed;
        } else {
            self.handoff = None;
            self.cancel(work);
        }
        self.state.queue = change.queue;
        Applied
    }

    // Legacy payloads lack availability flags. They cannot silently re-enable
    // a row that is disabled in the active or still pending selection.
    fn has_disabled(&self, tracks: &[TrackId]) -> bool {
        self.state
            .queue
            .iter()
            .chain(self.state.pending.iter().map(|p| &p.proposed))
            .any(|queue| tracks.iter().any(|&id| !queue.playable(id)))
    }

    fn guarded(&self, key: QueueKey) -> Option<&Queue> {
        self.state.queue.as_ref().filter(|q| q.key() == key)
    }

    fn bound(&self, binding: Binding) -> bool {
        self.active(binding) || self.output_is(binding, Phase::Paused) || self.can_control(binding)
    }

    fn active(&self, binding: Binding) -> bool {
        self.output_is(binding, Phase::Playing) || self.output_is(binding, Phase::Loaded)
    }

    fn output_is(&self, binding: Binding, phase: Phase) -> bool {
        self.state
            .output
            .is_some_and(|o| o.binding == binding && o.phase == phase)
    }

    fn pending_is(&self, id: RequestId, stage: Stage) -> bool {
        self.state
            .pending
            .as_ref()
            .is_some_and(|p| p.request_id == id && p.stage == stage)
    }

    fn fetch(&mut self, row: Row, work: &mut Vec<Work>) -> Prefetched {
        self.objects += 1;
        let object = ObjectId(self.objects);
        work.push(Work::Fetch(object, row));
        Prefetched {
            object,
            row,
            ready: false,
        }
    }

    fn select(&mut self, queue: Queue, work: &mut Vec<Work>) {
        self.natural_seen = None;
        self.state.last_skip = None;
        self.cancel(work);
        self.state.error = None;
        let row = queue.current();
        // Never reuse a prefetch from a different queue, even for the same track.
        let same_order = self
            .state
            .queue
            .as_ref()
            .is_some_and(|q| q.key().version == queue.key().version);
        if !same_order || self.state.prefetch.is_some_and(|pre| pre.row != row) {
            self.drop_prefetch(work);
        }
        let source = self
            .state
            .prefetch
            .take()
            .unwrap_or_else(|| self.fetch(row, work));
        self.requests += 1;
        self.state.pending = Some(Pending {
            request_id: RequestId(self.requests),
            track_id: row.track_id,
            occurrence: row.occurrence,
            object: source.object,
            stage: Stage::Downloading,
            autoplay: true,
            position_us: 0,
            start_frame: 0,
            restore_repeat: None,
            proposed: queue,
        });
        if source.ready {
            self.prepare(work);
        } else if self.stop_on_selection {
            // Natural advancement has already retired its output. A manual
            // selection stops now, but decoding still requires both receipts.
            self.begin_handoff(work);
        }
    }

    fn begin_handoff(&mut self, work: &mut Vec<Work>) {
        if let Some(out) = self.state.output.filter(|o| o.phase != Phase::Stopping) {
            self.handoff = Some(out.binding);
        }
        self.stop_output(work);
    }

    fn prepare(&mut self, work: &mut Vec<Work>) {
        self.begin_handoff(work);
        let pending = self.state.pending.as_mut().unwrap();
        if self.state.output.is_some() {
            pending.stage = Stage::WaitingForStop;
        } else {
            pending.stage = Stage::Decoding;
            work.push(Work::Decode(pending.request_id, pending.object));
        }
    }

    fn stop_output(&mut self, work: &mut Vec<Work>) {
        if let Some(output) = self
            .state
            .output
            .as_mut()
            .filter(|o| o.phase != Phase::Stopping)
        {
            output.phase = Phase::Stopping;
            work.push(Work::StopOutput(output.binding));
        }
    }

    fn drop_prefetch(&mut self, work: &mut Vec<Work>) {
        if let Some(pre) = self.state.prefetch.take() {
            work.push(Work::CancelPrefetch(pre.object));
        }
    }

    fn cancel(&mut self, work: &mut Vec<Work>) {
        if let Some(pending) = self.state.pending.take() {
            if pending.stage == Stage::Loading {
                self.stop_output(work);
            }
            work.push(Work::Cancel(pending.request_id, pending.object));
        }
    }

    fn fail(&mut self, reason: Reason, work: &mut Vec<Work>) {
        self.handoff = None;
        let pending = self.state.pending.as_ref().unwrap();
        self.state.error = Some(Failure {
            request_id: pending.request_id,
            row: pending.proposed.current(),
            reason,
            rejected_load: (reason == Reason::Output && pending.stage == Stage::Loading)
                .then_some(pending.queue_key()),
        });
        self.cancel(work);
    }
}
