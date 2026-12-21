use super::{flac, hash, route, Attempt, DashManifest, Error, Event, Prefix, Worker};
use futures_util::{stream::FuturesUnordered, StreamExt};
use playback_session::route_policy::Probe;
use reqwest::Url;
use ring::digest;
use std::collections::BTreeMap;
use std::sync::Mutex;
use tokio::sync::Notify;
use tokio_util::sync::CancellationToken;

// Match tidal_memory.MAX_PART_BYTES and dash_segment_template.
pub(super) const WINDOW: usize = 3;
// Width changes neither the three-slot assembly guarantee nor lookahead.
const LOOKAHEAD: usize = 6;
type Completions = [Option<Result<(), Error>>; LOOKAHEAD];
pub(super) const MAX_PART_BYTES: u64 = 32 * 1024 * 1024;

/// Expand one URL at a time. The session already selected one authorized
/// static representation and computed the count from its timeline.
pub(super) fn parts<'a>(
    initialization: &'a str,
    template: &'a str,
    start: u64,
    count: u32,
) -> Result<impl Iterator<Item = String> + 'a, Error> {
    if !(1..=20_000).contains(&count)
        || initialization.contains('$')
        || template.matches("$Number$").count() != 1
        || template.replace("$Number$", "").contains('$')
    {
        return Err(Error::Source);
    }
    let last = start
        .checked_add(u64::from(count - 1))
        .ok_or(Error::Source)?;
    // Fragments are never sent and URL normalization can remove path
    // segments. The request target itself must still vary by sequence.
    let target = route::provider(Url::parse(template).map_err(|_| Error::Source)?)?;
    if !target.path().contains("$Number$")
        && !target
            .query()
            .is_some_and(|query| query.contains("$Number$"))
    {
        return Err(Error::Source);
    }
    let expand = move |index: u64| template.replace("$Number$", &index.to_string());
    Ok(std::iter::once(initialization.to_owned()).chain((start..=last).map(expand)))
}

// Only full fragments in sequence order survive a failed attempt.
pub(super) struct Partial {
    identity: [u8; 32],
    initialization: [u8; 32],
    init_bytes: u64,
    media: Vec<Vec<u8>>,
    pub(super) bytes: u64,
}

impl Partial {
    pub(super) fn candidate(&self, plan: &DashManifest<'_>, limit: u64) -> Option<Probe> {
        if plan.identity().ok()? != self.identity {
            return None;
        }
        self.hint(plan, limit)
    }

    fn hint(&self, plan: &DashManifest<'_>, limit: u64) -> Option<Probe> {
        let room = limit
            .checked_sub(self.bytes)?
            .checked_sub(self.init_bytes)?;
        (room > 0 && self.media.len() < plan.timeline.len()).then(|| Probe::NextPiece {
            sequence: plan.start + self.media.len() as u64,
            limit: room.min(MAX_PART_BYTES),
        })
    }

    fn progress(&self, plan: &DashManifest<'_>, limit: u64, attempt: &Attempt<'_>) {
        (attempt.observe)(Event::Contiguous {
            bytes: self.init_bytes + self.bytes,
            sequence: self
                .media
                .len()
                .checked_sub(1)
                .map(|n| plan.start + n as u64),
        });
        if self.media.len() < plan.timeline.len() {
            (attempt.observe)(Event::Candidate(self.hint(plan, limit)));
        }
    }
}

impl DashManifest<'_> {
    fn identity(&self) -> Result<[u8; 32], Error> {
        if self.representation.trim().is_empty()
            || self.codec.trim().is_empty()
            || self.timescale == 0
            || !(1..=20_000).contains(&self.timeline.len())
        {
            return Err(Error::Source);
        }
        let mut key = digest::Context::new(&digest::SHA256);
        for field in [
            self.initialization,
            self.media_template,
            self.representation,
            self.codec,
        ] {
            key.update(&hash(field.as_bytes()));
        }
        key.update(&self.start.to_be_bytes());
        key.update(&self.timescale.to_be_bytes());
        let mut end = None;
        for &(start, duration) in self.timeline {
            if duration == 0 || end.is_some_and(|last| last != start) {
                return Err(Error::Source);
            }
            end = Some(start.checked_add(duration).ok_or(Error::Source)?);
            key.update(&start.to_be_bytes());
            key.update(&duration.to_be_bytes());
        }
        Ok(key.finish().as_ref().try_into().unwrap())
    }
}

struct Staged {
    data: Vec<u8>,
    evicted: CancellationToken,
    total: Option<u64>,
}

// Payloads include both in-flight bodies and completed pieces behind a gap.
// The lock is never held across I/O, callbacks or an await.
struct Window {
    // Excludes the committed prefix, includes every staged allocation.
    budget: u64,
    committed: u64,
    staged: BTreeMap<Option<u64>, Staged>,
    rejected: bool,
}

impl Window {
    // The driver guarantees only three maximum-sized assembly slots. Before
    // going beyond the original window reserve the worst case for every
    // outstanding GET, including the new one. A completed chunked response
    // now has a known size. No speculative request can displace the head.
    fn can_prefetch(&self, start: u64, head: usize, next: usize, done: &Completions) -> bool {
        let mut room = self.budget.min(WINDOW as u64 * MAX_PART_BYTES);
        for index in head..next {
            let slot = self.staged.get(&Some(start + index as u64));
            let bound = if done[index % LOOKAHEAD].is_some() {
                let Some(slot) = slot else {
                    return false; // evicted
                };
                slot.data.capacity() as u64
            } else {
                slot.and_then(|s| s.total).unwrap_or(MAX_PART_BYTES)
            };
            room = room.saturating_sub(bound);
        }
        room >= MAX_PART_BYTES
    }

    fn append(
        &mut self,
        sequence: Option<u64>,
        block: &[u8],
        total: Option<u64>,
        attempt: &Attempt<'_>,
    ) -> Result<(), Error> {
        let slot = self.staged.get(&sequence).ok_or(Error::Capacity)?;
        let charge = match total {
            Some(n) if slot.data.is_empty() => n,
            Some(_) => 0,
            None => block.len() as u64,
        };
        // A later response may already occupy the entire remaining budget.
        // Free its actual allocation before admitting the earlier bytes.
        let mut used: u64 = self.staged.values().map(|s| s.data.capacity() as u64).sum();
        while charge > self.budget - used {
            if self
                .staged
                .last_key_value()
                .is_none_or(|(&last, _)| last <= sequence)
            {
                return Err(Error::Capacity);
            }
            let (_, later) = self.staged.pop_last().unwrap();
            used -= later.data.capacity() as u64;
            later.evicted.cancel();
        }
        if charge > 0 {
            let staged: u64 = self.staged.values().map(|s| s.data.len() as u64).sum();
            attempt.admit(super::AdmissionPoint::Allocate {
                reserved: attempt.limit - self.budget + used + charge,
                occupied: self.committed + staged,
            })?;
        }
        let slot = self.staged.get_mut(&sequence).ok_or(Error::Capacity)?;
        flac::append(&mut slot.data, block, total)
    }

    fn commit(&mut self, sequence: Option<u64>) -> Result<Vec<u8>, Error> {
        let slot = self.staged.remove(&sequence).ok_or(Error::Capacity)?;
        self.budget -= slot.data.capacity() as u64;
        self.committed += slot.data.len() as u64;
        Ok(slot.data)
    }
}

#[test]
fn prefetch_charges_unfinished_unknown_bodies_at_the_part_limit() {
    let mut window = Window {
        budget: 256 * 1024 * 1024,
        committed: 0,
        staged: BTreeMap::new(),
        rejected: false,
    };
    let mut done: Completions = std::array::from_fn(|_| None);
    let chunked = || Staged {
        data: vec![1],
        evicted: CancellationToken::new(),
        total: None,
    };
    window.staged.insert(Some(9), chunked());
    done[2] = Some(Ok(()));
    // Two unknown outstanding bodies + one completed byte + a new GET
    // would exceed the driver's 96 MiB minimum assembly reservation.
    assert!(!window.can_prefetch(7, 0, 3, &done));
    window.staged.insert(Some(8), chunked());
    assert!(!window.can_prefetch(7, 0, 3, &done));
    window.staged.get_mut(&Some(8)).unwrap().total = Some(MAX_PART_BYTES - 1);
    assert!(window.can_prefetch(7, 0, 3, &done));
    done[1] = Some(Ok(()));
    window.budget = 2 * MAX_PART_BYTES + 1;
    assert!(!window.can_prefetch(7, 0, 3, &done));
    window.budget += 1;
    assert!(window.can_prefetch(7, 0, 3, &done));
}

impl Worker {
    async fn part(
        &self,
        url: String,
        sequence: Option<u64>,
        window: &Mutex<Window>,
        headers: Option<&Notify>,
        attempt: &Attempt<'_>,
    ) -> Result<(), Error> {
        attempt.check()?;
        let room = window.lock().unwrap().budget.min(MAX_PART_BYTES);
        if room == 0 {
            return Err(Error::Capacity);
        }
        let response = self
            .full(
                &url,
                || attempt.admit(super::AdmissionPoint::Request),
                || window.lock().unwrap().rejected = true,
            )
            .await?;
        let total = response.content_length();
        let evicted = CancellationToken::new();
        window.lock().unwrap().staged.insert(
            sequence,
            Staged {
                data: Vec::new(),
                evicted: evicted.clone(),
                total,
            },
        );
        // Content-Length may release part of a 32 MiB reservation while
        // the body is still pending. Never wake per body block.
        if let Some(headers) = headers {
            if total.is_some_and(|n| n < MAX_PART_BYTES) {
                headers.notify_one();
            }
        }
        let mut offset = 0;
        let body = flac::body(response, room, |block| {
            attempt.check()?;
            let bytes = block.len() as u64;
            window
                .lock()
                .unwrap()
                .append(sequence, block, total, attempt)?;
            (attempt.observe)(Event::Received {
                total,
                offset,
                bytes,
                sequence,
            });
            offset += bytes;
            Ok(())
        });
        let result = tokio::select! {
            biased;
            _ = evicted.cancelled() => Err(Error::Capacity),
            result = body => result.and_then(|_| attempt.check()),
        };
        if result.is_err() {
            // Do not wait until ordered consumption to release a failed part.
            window.lock().unwrap().staged.remove(&sequence);
        }
        result
    }

    pub(super) async fn probe_piece(
        &self,
        plan: DashManifest<'_>,
        prefix: &mut Prefix,
        sequence: u64,
        limit: u64,
        attempt: &Attempt<'_>,
    ) -> Result<u64, Error> {
        // Revalidate initialization on the new route. The account check
        // and the ordinary per-part limit apply to both requests.
        let window = Mutex::new(Window {
            budget: limit.checked_sub(prefix.bytes()).ok_or(Error::Capacity)?,
            committed: prefix.bytes(),
            staged: BTreeMap::new(),
            rejected: false,
        });
        self.part(plan.initialization.to_owned(), None, &window, None, attempt)
            .await?;
        let initial = window.lock().unwrap().commit(None)?;
        let saved = prefix.dash.as_mut().ok_or(Error::Source)?;
        if saved.initialization != hash(&initial) {
            prefix.restart(attempt);
            return Err(Error::Incomplete);
        }
        // Admission has checked the manifest and the first missing number.
        let url = plan
            .media_template
            .replace("$Number$", &sequence.to_string());
        self.part(url, Some(sequence), &window, None, attempt)
            .await?;
        attempt.check()?;
        let data = window.lock().unwrap().commit(Some(sequence))?;
        let bytes = data.len() as u64;
        saved.bytes += bytes;
        saved.media.push(data);
        saved.progress(&plan, limit, attempt);
        Ok(bytes)
    }

    pub(super) async fn fragments(
        &self,
        plan: DashManifest<'_>,
        prefix: &mut Prefix,
        limit: u64,
        attempt: &Attempt<'_>,
    ) -> Result<Vec<Vec<u8>>, Error> {
        let identity = plan.identity()?;
        let mut urls = parts(
            plan.initialization,
            plan.media_template,
            plan.start,
            plan.timeline.len() as u32,
        )?;
        if prefix.file.is_some()
            || prefix
                .dash
                .as_ref()
                .is_some_and(|old| old.identity != identity)
        {
            prefix.restart(attempt);
        }
        let available = limit.checked_sub(prefix.bytes()).ok_or(Error::Capacity)?;
        let window = Mutex::new(Window {
            budget: available,
            committed: prefix.bytes(),
            staged: BTreeMap::new(),
            rejected: false,
        });
        let init_url = urls.next().ok_or(Error::Source)?;
        let initial = if let Some(init) = attempt.checkpoint.and_then(|cp| cp.initialization) {
            if init.is_empty()
                || init.len() as u64 > available.min(MAX_PART_BYTES)
                || prefix.bytes() != 0
            {
                return Err(Error::Source);
            }
            attempt.admit(super::AdmissionPoint::Allocate {
                reserved: init.len() as u64,
                occupied: 0,
            })?;
            let mut window = window.lock().unwrap();
            window.budget -= init.len() as u64;
            window.committed += init.len() as u64;
            init.to_vec()
        } else {
            self.part(init_url, None, &window, None, attempt).await?;
            window.lock().unwrap().commit(None)?
        };
        let initialization = hash(&initial);
        if prefix
            .dash
            .as_ref()
            .is_some_and(|old| old.initialization != initialization)
        {
            let released = prefix.bytes();
            prefix.restart(attempt);
            let mut window = window.lock().unwrap();
            window.budget += released;
            window.committed -= released;
        }
        let saved = prefix.dash.get_or_insert_with(|| Partial {
            identity,
            initialization,
            init_bytes: initial.len() as u64,
            media: Vec::with_capacity(plan.timeline.len() + 1),
            bytes: 0,
        });
        let first_missing = saved.media.len();
        saved.progress(&plan, limit, attempt);

        // Futures stay owned by this attempt. A completion frees a GET
        // immediately, but only a contiguous run can advance the prefix.
        let headers = (self.dash_width > WINDOW).then(Notify::new);
        let mut pending = FuturesUnordered::new();
        let mut done: Completions = std::array::from_fn(|_| None);
        let mut next = first_missing;
        let mut urls = urls.skip(first_missing);
        let mut failed = false;
        while saved.media.len() < plan.timeline.len() {
            let head = saved.media.len();
            let mut blocked_on_size = false;
            while !failed
                && pending.len() < self.dash_width
                && next < plan.timeline.len()
                && next - head < LOOKAHEAD
            {
                if next - head >= WINDOW
                    && !window
                        .lock()
                        .unwrap()
                        .can_prefetch(plan.start, head, next, &done)
                {
                    blocked_on_size = true;
                    break;
                }
                let url = urls.next().ok_or(Error::Source)?;
                let index = next;
                let part = self.part(
                    url,
                    Some(plan.start + index as u64),
                    &window,
                    headers.as_ref(),
                    attempt,
                );
                pending.push(async move { (index, part.await) });
                next += 1;
            }

            // Each poll yields the first completed child. Fence denials
            // before polling any sibling (including a redirect) or refilling.
            let (index, result) =
                if let Some(headers) = headers.as_ref().filter(|_| blocked_on_size) {
                    tokio::select! {
                        biased;
                        part = pending.next() => part,
                        _ = headers.notified() => continue,
                    }
                } else {
                    pending.next().await
                }
                .ok_or(Error::Incomplete)?;
            match result {
                Err(
                    e @ (Error::Http(401 | 403 | 429 | 503)
                    | Error::RetryAfter(_, _)
                    | Error::Cancelled
                    | Error::Expired),
                ) => return Err(e),
                // Invalid or duplicate Retry-After maps to Incomplete,
                // just like malformed framing. Only a denial is terminal.
                Err(e) if window.lock().unwrap().rejected => return Err(e),
                Err(_) => failed = true, // finish earlier fragments for resume
                Ok(()) => {}
            }
            done[index % LOOKAHEAD] = Some(result);
            attempt.check()?;
            while let Some(result) = done[saved.media.len() % LOOKAHEAD].take() {
                result?;
                let sequence = plan.start + saved.media.len() as u64;
                let data = window.lock().unwrap().commit(Some(sequence))?;
                saved.bytes += data.len() as u64;
                saved.media.push(data);
                saved.progress(&plan, limit, attempt);
                attempt.check()?;
            }
        }
        attempt.check()?;
        let mut media = prefix.dash.take().ok_or(Error::Incomplete)?.media;
        media.insert(0, initial);
        Ok(media)
    }
}
