//! Optional media worker. Build via this manifest only. The session owner
//! supplies an authorized source and runs the future on an I/O worker
//! with a Tokio runtime, outside all playback and real-time threads.
mod dash;
pub mod driver;
mod flac;
mod probe;
mod route;
pub mod routing;

use std::io::Write;
use std::time::Duration;
use tokio::time::Instant;

pub use tokio_util::sync::CancellationToken;

pub const VERSION: &str = env!("CARGO_PKG_VERSION");

/// Keep signed URLs and transport diagnostics out of session events.
#[derive(Debug, PartialEq, Eq)]
pub enum Error {
    Source,
    Route,
    Network,
    Http(u16),
    RetryAfter(u16, u64),
    /// A framed response stopped mid-body. Retain only verified prefixes.
    BodyInterrupted,
    Incomplete,
    Capacity,
    Sink,
    Cancelled,
    Expired,
}

/// A freshly authorized source. Drop its Prefix when the entitlement or
/// selection scope changes. Expiry is a monotonic deadline per attempt.
#[derive(Clone, Copy)]
pub enum Source<'a> {
    Flac(&'a str),
    Dash(DashManifest<'a>),
}

/// The selected, authorized static representation. Each expanded timeline
/// entry is (start tick, duration in ticks), in sequence-number order.
#[derive(Clone, Copy)]
pub struct DashManifest<'a> {
    pub initialization: &'a str,
    pub media_template: &'a str,
    pub start: u64,
    pub representation: &'a str,
    pub codec: &'a str,
    pub timescale: u64,
    pub timeline: &'a [(u64, u64)],
}

/// Private, RAM-only state. No media escapes until every byte is verified.
#[derive(Default)]
pub struct Prefix {
    file: Option<flac::Partial>,
    dash: Option<dash::Partial>,
}

impl Prefix {
    fn restart(&mut self, attempt: &Attempt<'_>) {
        let discarded = self.bytes();
        *self = Self::default();
        if discarded > 0 {
            (attempt.observe)(Event::Restart { discarded });
        }
    }

    /// Bytes retained for reuse. DASH initialization is fetched afresh.
    pub fn bytes(&self) -> u64 {
        self.file.as_ref().map_or(0, |file| file.data.len() as u64)
            + self.dash.as_ref().map_or(0, |dash| dash.bytes)
    }

    /// Payload allocation retained between attempts. A known-length file
    /// reserves its full size once to avoid reallocating on each TLS read.
    pub fn reserved_bytes(&self) -> u64 {
        self.file
            .as_ref()
            .map_or_else(|| self.bytes(), |file| file.data.capacity() as u64)
    }
}

/// Synchronous, nonblocking observations on the I/O worker. Count Received
/// even for failed parts. Only Contiguous advances usable progress.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Event {
    /// During receive, a hint after nonterminal Contiguous or before a resumed file.
    /// A probe need not publish another hint.
    /// Clear on Restart, Contiguous or exit. Recheck Prefix::candidate
    /// after the old attempt has fully drained.
    Candidate(Option<playback_session::route_policy::Probe>),
    /// Offset and advertised total within this file, initialization or
    /// numbered fragment. A resumed file includes the retained prefix.
    Received {
        total: Option<u64>,
        offset: u64,
        bytes: u64,
        sequence: Option<u64>,
    },
    Contiguous {
        bytes: u64,
        sequence: Option<u64>,
    },
    Restart {
        discarded: u64,
    },
}

/// Optional owner checkpoint. Everything is borrowed only until download exits.
/// Allocate includes retained and staged payloads, excluding the final sink.
#[derive(Clone, Copy)]
pub enum AdmissionPoint {
    Dispatch,
    /// Fresh file GET within an existing attempt after a rejected range.
    Reopen,
    Request,
    /// Reserved target versus payload already written into existing pages.
    Allocate {
        reserved: u64,
        occupied: u64,
    },
}

#[derive(Clone, Copy)]
pub struct Checkpoint<'a> {
    pub admit: &'a (dyn Fn(AdmissionPoint) -> bool + Sync),
    /// Already authenticated initialization from an equivalence lookup.
    /// Consumed on the first dispatch only. Resume always checks it afresh.
    pub initialization: Option<&'a [u8]>,
    /// Provider deadline while receiving. None only for a one-shot source
    /// with no explicit expiry. Dispatch and retries still need a live offer.
    pub receive_expires: Option<Instant>,
}

fn receive_expiry(offer: Instant, checkpoint: Option<Checkpoint<'_>>) -> Option<Instant> {
    checkpoint.map_or(Some(offer), |cp| cp.receive_expires)
}

async fn wait_for_expiry(at: Option<Instant>) {
    match at {
        Some(at) => tokio::time::sleep_until(at).await,
        None => std::future::pending().await,
    }
}

struct Attempt<'a> {
    checkpoint: Option<Checkpoint<'a>>,
    limit: u64,
    cancel: &'a CancellationToken,
    expires: Instant,
    observe: &'a (dyn Fn(Event) + Sync),
}

impl Attempt<'_> {
    fn admit(&self, point: AdmissionPoint) -> Result<(), Error> {
        self.check()?;
        if matches!(point, AdmissionPoint::Dispatch | AdmissionPoint::Reopen)
            && Instant::now() >= self.expires
        {
            return Err(Error::Expired);
        }
        if self.checkpoint.is_some_and(|cp| !(cp.admit)(point)) {
            return Err(Error::Cancelled);
        }
        Ok(())
    }

    fn check(&self) -> Result<(), Error> {
        if self.cancel.is_cancelled() {
            Err(Error::Cancelled)
        } else if receive_expiry(self.expires, self.checkpoint).is_some_and(|at| Instant::now() >= at)
        {
            Err(Error::Expired)
        } else {
            Ok(())
        }
    }
}

fn hash(bytes: &[u8]) -> [u8; 32] {
    ring::digest::digest(&ring::digest::SHA256, bytes)
        .as_ref()
        .try_into()
        .unwrap()
}

/// Whole media only. The provider and session layers own entitlement,
/// manifest selection and expiry. Invalidate stale grants via cancellation.
pub enum Media<'a> {
    Flac(&'a str),
    Dash {
        initialization: &'a str,
        media_template: &'a str,
        start: u64,
        count: u32,
    },
}

pub struct Worker {
    client: reqwest::Client,
    fixed_warp: bool,
    dash_width: usize,
    admission: std::sync::Arc<routing::Admission>,
}

impl Worker {
    /// Success transfers ownership of the complete ordered RAM buffers.
    /// Check current entitlement, playback intent and decode before publishing.
    pub async fn resume(
        &self,
        source: Source<'_>,
        prefix: &mut Prefix,
        limit: u64,
        expires: Instant,
        cancel: &CancellationToken,
    ) -> Result<Vec<Vec<u8>>, Error> {
        self.resume_with(source, prefix, limit, expires, cancel, |_| {})
            .await
    }

    pub async fn resume_with(
        &self,
        source: Source<'_>,
        prefix: &mut Prefix,
        limit: u64,
        expires: Instant,
        cancel: &CancellationToken,
        observe: impl Fn(Event) + Sync,
    ) -> Result<Vec<Vec<u8>>, Error> {
        self.resume_checked(
            prefix,
            routing::Request {
                source,
                limit,
                expires,
                cancel,
            },
            &observe,
            None,
        )
        .await
    }

    async fn resume_checked(
        &self,
        prefix: &mut Prefix,
        request: routing::Request<'_>,
        observe: &(dyn Fn(Event) + Sync),
        checkpoint: Option<Checkpoint<'_>>,
    ) -> Result<Vec<Vec<u8>>, Error> {
        let routing::Request {
            source,
            limit,
            expires,
            cancel,
        } = request;
        let attempt = Attempt {
            limit,
            checkpoint,
            cancel,
            expires,
            observe,
        };
        attempt.check()?;
        let transfer = async {
            match source {
                Source::Flac(url) => {
                    if prefix.dash.is_some() {
                        prefix.restart(&attempt);
                    }
                    self.file(url, prefix, limit, &attempt).await
                }
                Source::Dash(plan) => self.fragments(plan, prefix, limit, &attempt).await,
            }
        };
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(Error::Cancelled),
            _ = wait_for_expiry(receive_expiry(expires, checkpoint)) => Err(Error::Expired),
            result = transfer => {
                attempt.check()?;
                result
            }
        }
    }

    /// Snapshot the player's media_proxy_route() and TIDAL_EXTREME_MEDIA_PROXY.
    /// Route changes take effect on new workers, never as a silent retry.
    pub fn new(route: &str, proxy: Option<&str>) -> Result<Self, Error> {
        Self::build(reqwest::Client::builder(), route, proxy)
    }

    fn build(
        builder: reqwest::ClientBuilder,
        route: &str,
        proxy: Option<&str>,
    ) -> Result<Self, Error> {
        Ok(Self {
            client: route::client(builder, route, proxy)?,
            fixed_warp: route == "warp_fixed",
            dash_width: dash::WINDOW,
            admission: Default::default(),
        })
    }

    /// Stream into a fresh, unpublished, nonblocking RAM sink. Only Ok
    /// denotes a complete transfer. Discard partial bytes on any error.
    /// Check ownership and decode integrity before publishing the media.
    pub async fn download(
        &self,
        media: Media<'_>,
        sink: &mut impl Write,
        limit: u64,
        cancel: &CancellationToken,
    ) -> Result<u64, Error> {
        let transfer = async {
            match media {
                Media::Flac(url) => self.object(url, sink, limit, cancel).await,
                Media::Dash {
                    initialization,
                    media_template,
                    start,
                    count,
                } => {
                    let mut received = 0;
                    for url in dash::parts(initialization, media_template, start, count)? {
                        let room = (limit - received).min(dash::MAX_PART_BYTES);
                        received += self.object(&url, sink, room, cancel).await?;
                    }
                    Ok(received)
                }
            }
        };
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(Error::Cancelled),
            result = transfer => result,
        }
    }
}
#[cfg(test)]
#[path = "../tests/transfer.rs"]
mod tests;
