//! Translate transport receipts to per-transfer route decisions. The caller
//! shares one admission gate across jobs on the same provider account.
use super::Error;
use playback_session::route_policy::Outcome;
use reqwest::header::{HeaderMap, DATE, RETRY_AFTER};
use std::time::SystemTime;

pub(super) fn rejection(status: u16, headers: &HeaderMap) -> Error {
    let mut fields = headers.get_all(RETRY_AFTER).iter();
    let Some(header) = fields.next() else {
        return Error::Http(status);
    };
    if fields.next().is_some() {
        return Error::Incomplete;
    }
    let Ok(field) = header.to_str() else {
        return Error::Incomplete;
    };
    let field = field.trim();
    let delay = if !field.is_empty() && field.bytes().all(|b| b.is_ascii_digit()) {
        field
            .parse::<u64>()
            .unwrap_or(u64::MAX)
            .saturating_mul(1000)
    } else if let Ok(until) = httpdate::parse_http_date(field) {
        // Never shorten a provider deadline because of a fast local clock.
        let now = SystemTime::now();
        let baseline = headers
            .get(DATE)
            .and_then(|v| v.to_str().ok())
            .and_then(|d| httpdate::parse_http_date(d).ok())
            .map_or(now, |date| date.min(now));
        let delay = until.duration_since(baseline).unwrap_or_default();
        u64::try_from(delay.as_nanos().div_ceil(1_000_000)).unwrap_or(u64::MAX)
    } else {
        return Error::Incomplete;
    };
    Error::RetryAfter(status, delay)
}

use super::{CancellationToken, Event, Instant, Prefix, Source, Worker};
use std::sync::{Arc, Mutex};

pub struct Request<'a> {
    pub source: Source<'a>,
    pub limit: u64,
    pub expires: Instant,
    pub cancel: &'a CancellationToken,
}

/// One account-scoped delay shared across generations, workers and routes.
/// Store at header receipt so even out-of-order speculative failures fence
/// further requests before the ordered DASH consumer reaches the failed part.
pub struct Admission {
    origin: Instant,
    hold: Mutex<(u16, u64)>,
}

impl Default for Admission {
    fn default() -> Self {
        Self {
            origin: Instant::now(),
            hold: Mutex::new((0, 0)),
        }
    }
}

impl Admission {
    pub fn now_ms(&self) -> u64 {
        self.origin
            .elapsed()
            .as_millis()
            .try_into()
            .unwrap_or(u64::MAX)
    }

    pub fn remaining_ms(&self, now_ms: u64) -> u64 {
        self.hold.lock().unwrap().1.saturating_sub(now_ms)
    }

    pub(super) fn check(&self) -> Result<(), Error> {
        let (code, until) = *self.hold.lock().unwrap();
        let left = until.saturating_sub(self.now_ms());
        if left > 0 {
            Err(Error::RetryAfter(code, left))
        } else {
            Ok(())
        }
    }

    pub(super) fn record(&self, error: &Error) {
        if let Error::RetryAfter(code, ms) = *error {
            let now = self.origin.elapsed().as_nanos().div_ceil(1_000_000);
            let until = u64::try_from(now).unwrap_or(u64::MAX).saturating_add(ms);
            let mut held = self.hold.lock().unwrap();
            if until > held.1 {
                *held = (code, until);
            }
        }
    }

    /// now_ms must be from this admission's monotonic origin.
    pub fn classify(&self, now_ms: u64, error: &Error) -> Outcome {
        match *error {
            Error::Http(401 | 403) | Error::Expired => Outcome::Unauthorized,
            Error::RetryAfter(_, _) => Outcome::RetryAfter(self.remaining_ms(now_ms)),
            Error::Http(500..=599) | Error::Network => Outcome::Transient,
            _ => Outcome::Fatal,
        }
    }

    pub async fn receive(
        self: &Arc<Self>,
        worker: &Worker,
        request: Request<'_>,
        prefix: &mut Prefix,
        observe: impl Fn(Event) + Sync,
    ) -> Result<Vec<Vec<u8>>, Error> {
        self.receive_checked(worker, request, prefix, observe, None)
            .await
    }

    pub(crate) async fn receive_checked(
        self: &Arc<Self>,
        worker: &Worker,
        request: Request<'_>,
        prefix: &mut Prefix,
        observe: impl Fn(Event) + Sync,
        checkpoint: Option<super::Checkpoint<'_>>,
    ) -> Result<Vec<Vec<u8>>, Error> {
        super::Attempt {
            limit: request.limit,
            checkpoint,
            cancel: request.cancel,
            expires: request.expires,
            observe: &observe,
        }
        .admit(super::AdmissionPoint::Dispatch)?;
        self.check()?;
        let scoped = Worker {
            client: worker.client.clone(),
            fixed_warp: worker.fixed_warp,
            dash_width: worker.dash_width,
            admission: self.clone(),
        };
        scoped
            .resume_checked(prefix, request, &observe, checkpoint)
            .await
    }
}

#[cfg(test)]
mod checks {
    use super::*;
    use reqwest::header::HeaderValue;
    #[test]
    fn date_delay_duplicate_fields_and_existing_longer_hold() {
        let mut headers = HeaderMap::new();
        headers.insert(
            DATE,
            HeaderValue::from_static("Sun, 06 Nov 1994 08:49:37 GMT"),
        );
        headers.insert(
            RETRY_AFTER,
            HeaderValue::from_static("Sun, 06 Nov 1994 08:49:58 GMT"),
        );
        assert_eq!(rejection(503, &headers), Error::RetryAfter(503, 21_000));
        headers.append(RETRY_AFTER, HeaderValue::from_static("1"));
        assert_eq!(rejection(503, &headers), Error::Incomplete);
        headers.insert(
            RETRY_AFTER,
            HeaderValue::from_static("9999999999999999999999999"),
        );
        assert_eq!(rejection(429, &headers), Error::RetryAfter(429, u64::MAX));
        let gate = Admission::default();
        gate.record(&Error::RetryAfter(429, 30_000));
        gate.record(&Error::RetryAfter(503, 2_000));
        assert!(matches!(
            gate.check(),
            Err(Error::RetryAfter(429, 20_000..))
        ));
    }

    #[tokio::test]
    async fn revoked_or_expired_requests_do_not_wait_behind_a_provider_hold() {
        let gate = Arc::new(Admission::default());
        gate.record(&Error::RetryAfter(429, 30_000));
        let worker = Worker::new("direct", None).unwrap();
        for expired in [false, true] {
            let token = CancellationToken::new();
            if !expired {
                token.cancel();
            }
            let request = Request {
                source: Source::Flac("https://local.invalid/"),
                limit: 7,
                expires: Instant::now(),
                cancel: &token,
            };
            assert_eq!(
                gate.receive(&worker, request, &mut Prefix::default(), |_| {})
                    .await,
                Err(if expired {
                    Error::Expired
                } else {
                    Error::Cancelled
                })
            );
        }
    }
}
