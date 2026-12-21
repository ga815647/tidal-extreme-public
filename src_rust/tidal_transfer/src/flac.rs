use super::{hash, route, Attempt, CancellationToken, Error, Event, Prefix, Worker};
use playback_session::route_policy::Probe;
use reqwest::{
    header::{self, HeaderValue},
    Response, Url,
};
use std::io::Write;

pub(super) struct Partial {
    source: [u8; 32],
    tag: HeaderValue,
    total: u64,
    probe_complete: bool,
    pub(super) data: Vec<u8>,
}

struct Range<'a> {
    file: &'a Partial,
    // Exclusive end for bounded probes. Normal resumes read through EOF.
    end: Option<u64>,
}

// Use the existing file reservation, even when no spare memory remains.
// Dropping the future (including timeout) must roll back a partial probe.
struct PendingRange<'a> {
    data: &'a mut Vec<u8>,
    keep: usize,
}

impl Drop for PendingRange<'_> {
    fn drop(&mut self) {
        self.data.truncate(self.keep);
    }
}

fn strong_tag(response: &Response) -> Option<HeaderValue> {
    let mut tags = response.headers().get_all(header::ETAG).iter();
    let tag = tags.next()?;
    let inner = tag.as_bytes().strip_prefix(b"\"")?.strip_suffix(b"\"")?;
    (tags.next().is_none()
        && inner
            .iter()
            .all(|b| matches!(b, 0x21 | 0x23..=0x7e | 0x80..=0xff)))
    .then(|| tag.clone())
}

impl Partial {
    pub(super) fn candidate(&self, url: &str, limit: u64) -> Option<Probe> {
        if self.source != hash(url.as_bytes()) {
            return None;
        }
        self.hint(limit)
    }

    fn hint(&self, limit: u64) -> Option<Probe> {
        let offset = self.data.len() as u64;
        (offset > 0 && offset < self.total && self.total <= limit).then(|| Probe::StrongRange {
            offset,
            length: (self.total - offset).min(256 * 1024),
        })
    }

    fn verify(&self, response: &Response, end: u64) -> Result<(), Error> {
        let expected = format!("bytes {}-{}/{}", self.data.len(), end - 1, self.total);
        let mut ranges = response.headers().get_all(header::CONTENT_RANGE).iter();
        // One range only. Multipart framing is never raw file data, even
        // if an outer Content-Range incorrectly claims the expected span.
        let mut types = response.headers().get_all(header::CONTENT_TYPE).iter();
        let multipart = types.next().is_some_and(|value| {
            value.to_str().map_or(true, |v| {
                v.split_once('/')
                    .is_some_and(|(kind, _)| kind.trim().eq_ignore_ascii_case("multipart"))
            })
        });
        if ranges.next().is_none_or(|v| v != expected.as_str())
            || ranges.next().is_some()
            || multipart
            || types.next().is_some()
            || strong_tag(response).as_ref() != Some(&self.tag)
            || response.content_length() != Some(end - self.data.len() as u64)
        {
            return Err(Error::Incomplete);
        }
        Ok(())
    }
}

impl Worker {
    async fn open(
        &self,
        source: &str,
        check: impl Fn() -> Result<(), Error>,
        range: Option<Range<'_>>,
        on_rejection: impl FnOnce(),
    ) -> Result<(Response, bool), Error> {
        let mut url = route::provider(Url::parse(source).map_err(|_| Error::Source)?)?;
        for hop in 0..=10 {
            check()?;
            if self.fixed_warp
                && !url
                    .host_str()
                    .is_some_and(|h| h.ends_with(".audio.tidal.com"))
            {
                return Err(Error::Route);
            }
            let mut request = self
                .client
                .get(url.clone())
                .header(header::ACCEPT_ENCODING, "identity");
            // Validators are scoped to one exact resource. Never forward
            // them, even to a different path on the same provider.
            let resume = range.as_ref().filter(|_| hop == 0);
            if let Some(Range { file, end }) = resume {
                let last = end.map(|n| (n - 1).to_string()).unwrap_or_default();
                request = request
                    .header(header::RANGE, format!("bytes={}-{last}", file.data.len()))
                    .header(header::IF_RANGE, file.tag.clone());
            }
            check()?;
            self.admission.check()?;
            let response = match request.send().await {
                Ok(response) => response,
                Err(error) => {
                    // Revocation and expiry outrank even a simultaneous outage.
                    check()?;
                    return Err(header_error(error));
                }
            };
            match response.status().as_u16() {
                // A bounded probe cannot follow a redirect without losing
                // its validator, or turn a 200 into a whole-file transfer.
                200 | 301 | 302 | 303 | 307 | 308 if resume.is_some_and(|r| r.end.is_some()) => {
                    return Err(Error::Incomplete)
                }
                200 => return Ok((response, hop == 0)),
                206 if resume.is_some() => return Ok((response, true)),
                301 | 302 | 303 | 307 | 308 => {
                    let next = response
                        .headers()
                        .get(header::LOCATION)
                        .and_then(|h| h.to_str().ok())
                        .ok_or(Error::Source)?;
                    url = route::provider(url.join(next).map_err(|_| Error::Source)?)?;
                }
                status @ (429 | 503) => {
                    on_rejection();
                    let error = super::routing::rejection(status, response.headers());
                    self.admission.record(&error);
                    return Err(error);
                }
                status => return Err(Error::Http(status)),
            }
        }
        Err(Error::Source)
    }

    pub(super) async fn full(
        &self,
        url: &str,
        check: impl Fn() -> Result<(), Error>,
        on_rejection: impl FnOnce(),
    ) -> Result<Response, Error> {
        self.open(url, check, None, on_rejection)
            .await
            .map(|(response, _)| response)
    }

    pub(super) async fn probe_range(
        &self,
        url: &str,
        file: &mut Partial,
        length: u64,
        attempt: &Attempt<'_>,
    ) -> Result<u64, Error> {
        // Admission has matched offset and length against the current hint.
        let end = file.data.len() as u64 + length;
        let (response, _) = self
            .open(
                url,
                || attempt.admit(super::AdmissionPoint::Request),
                Some(Range {
                    file,
                    end: Some(end),
                }),
                || {},
            )
            .await?;
        file.verify(&response, end)?;
        let mut pending = PendingRange {
            keep: file.data.len(),
            data: &mut file.data,
        };
        body(response, length, |block| {
            attempt.check()?;
            (attempt.observe)(Event::Received {
                total: Some(file.total),
                offset: pending.data.len() as u64,
                bytes: block.len() as u64,
                sequence: None,
            });
            attempt.check()?;
            append(pending.data, block, Some(file.total))
        })
        .await?;
        attempt.check()?;
        pending.keep = pending.data.len();
        file.probe_complete = end == file.total;
        (attempt.observe)(Event::Contiguous {
            bytes: end,
            sequence: None,
        });
        Ok(length)
    }

    pub(super) async fn file(
        &self,
        url: &str,
        prefix: &mut Prefix,
        limit: u64,
        attempt: &Attempt<'_>,
    ) -> Result<Vec<Vec<u8>>, Error> {
        let source = hash(url.as_bytes());
        if prefix.file.as_ref().is_some_and(|p| {
            p.source != source
                || p.data.is_empty()
                || (!p.probe_complete && p.data.len() as u64 >= p.total)
        }) {
            prefix.restart(attempt);
        }
        if limit == 0 || prefix.file.as_ref().is_some_and(|p| p.total > limit) {
            return Err(Error::Capacity);
        }
        if let Some(file) = prefix.file.as_ref() {
            if file.probe_complete {
                attempt.check()?;
                return Ok(vec![prefix.file.take().unwrap().data]);
            }
            (attempt.observe)(Event::Candidate(file.hint(limit)));
        }
        let (response, direct) = match self
            .open(
                url,
                || attempt.admit(super::AdmissionPoint::Request),
                prefix.file.as_ref().map(|file| Range { file, end: None }),
                || {},
            )
            .await
        {
            Err(Error::Http(416)) if prefix.file.is_some() => {
                prefix.restart(attempt);
                attempt.check()?;
                self.open(
                    url,
                    || attempt.admit(super::AdmissionPoint::Request),
                    None,
                    || {},
                )
                .await?
            }
            other => other?,
        };
        attempt.check()?;
        let length = response.content_length();
        if response.status() == 206 {
            let file = prefix.file.as_ref().ok_or(Error::Incomplete)?;
            if let Err(error) = file.verify(&response, file.total) {
                prefix.restart(attempt);
                return Err(error);
            }
        } else {
            prefix.restart(attempt);
            // A complete response without a reliable identity is still
            // playable, but its bytes cannot survive a failed attempt.
            if let (true, Some(total), Some(tag)) = (direct, length, strong_tag(&response)) {
                prefix.file = Some(Partial {
                    source,
                    tag,
                    total,
                    probe_complete: false,
                    data: Vec::new(),
                });
            }
        }
        let mut fresh = Vec::new();
        let room = limit - prefix.bytes();
        let total = length.map(|n| n + prefix.bytes());
        body(response, room, |block| {
            attempt.check()?;
            let data = prefix.file.as_mut().map_or(&mut fresh, |p| &mut p.data);
            (attempt.observe)(Event::Received {
                total,
                offset: data.len() as u64,
                bytes: block.len() as u64,
                sequence: None,
            });
            if data.is_empty() || total.is_none() {
                attempt.admit(super::AdmissionPoint::Allocate {
                    reserved: total.unwrap_or((data.len() + block.len()) as u64),
                    occupied: data.len() as u64,
                })?;
            }
            append(data, block, total)?;
            (attempt.observe)(Event::Contiguous {
                bytes: data.len() as u64,
                sequence: None,
            });
            if total != Some(data.len() as u64) {
                (attempt.observe)(Event::Candidate(
                    prefix.file.as_ref().and_then(|f| f.hint(limit)),
                ));
            }
            attempt.check()
        })
        .await?;
        attempt.check()?;
        Ok(vec![prefix.file.take().map_or(fresh, |p| p.data)])
    }

    /// D1 one-shot stream into an unpublished caller-owned sink.
    pub(super) async fn object(
        &self,
        url: &str,
        sink: &mut impl Write,
        limit: u64,
        cancel: &CancellationToken,
    ) -> Result<u64, Error> {
        if limit == 0 {
            return Err(Error::Capacity);
        }
        let response = self
            .full(
                url,
                || {
                    if cancel.is_cancelled() {
                        Err(Error::Cancelled)
                    } else {
                        Ok(())
                    }
                },
                || {},
            )
            .await?;
        let size = body(response, limit, |mut pending| {
            while !pending.is_empty() {
                if cancel.is_cancelled() {
                    return Err(Error::Cancelled);
                }
                match sink.write(pending) {
                    Ok(n) if n > 0 && n <= pending.len() => pending = &pending[n..],
                    _ => return Err(Error::Sink),
                }
            }
            Ok(())
        })
        .await?;
        if cancel.is_cancelled() {
            return Err(Error::Cancelled);
        }
        Ok(size)
    }
}

pub(super) fn append(data: &mut Vec<u8>, block: &[u8], total: Option<u64>) -> Result<(), Error> {
    let additional = if data.is_empty() {
        usize::try_from(total.unwrap_or(block.len() as u64)).map_err(|_| Error::Capacity)?
    } else {
        block.len()
    };
    data.try_reserve_exact(additional)
        .map_err(|_| Error::Capacity)?;
    data.extend_from_slice(block);
    Ok(())
}

// send() includes HTTP response parsing. A malformed reply must never
// authorize a second request on another path. Restrict failover to a
// failed connection (including connect timeout) or a broken socket.
// TLS peers may close before sending a status line. Keep parser errors
// terminal, but surface an interrupted socket or read timeout to the policy.
fn header_error(error: reqwest::Error) -> Error {
    use std::io::ErrorKind::*;
    let mut cause: Option<&dyn std::error::Error> = Some(&error);
    while let Some(err) = cause {
        if let Some(io) = err.downcast_ref::<std::io::Error>() {
            match io.kind() {
                InvalidData | InvalidInput => return Error::Incomplete,
                ConnectionReset | ConnectionAborted | BrokenPipe | UnexpectedEof | TimedOut => {
                    return Error::Network
                }
                _ => {}
            }
        }
        cause = err.source();
    }
    if error.is_connect() || error.is_timeout() {
        Error::Network
    } else {
        Error::Incomplete
    }
}

fn body_error(error: reqwest::Error) -> Error {
    use std::io::ErrorKind::*;
    if error.is_timeout() {
        return Error::BodyInterrupted;
    }
    // The chunk decoder also reports malformed framing as a read error.
    // Only retry explicit transport interruptions, never parser failures.
    let mut cause: Option<&dyn std::error::Error> = Some(&error);
    while let Some(err) = cause {
        if let Some(io) = err.downcast_ref::<std::io::Error>() {
            return match io.kind() {
                UnexpectedEof | ConnectionReset | ConnectionAborted | TimedOut | BrokenPipe => {
                    Error::BodyInterrupted
                }
                _ => Error::Incomplete,
            };
        }
        cause = err.source();
    }
    Error::Incomplete
}

pub(super) async fn body(
    mut response: Response,
    limit: u64,
    mut accept: impl FnMut(&[u8]) -> Result<(), Error>,
) -> Result<u64, Error> {
    let headers = response.headers();
    let length = response.content_length();
    // A close-delimited body cannot distinguish EOF from truncation.
    // Require one framing mode and inspect every Transfer-Encoding line.
    let mut encodings = headers.get_all(header::TRANSFER_ENCODING).iter();
    let framed = match (encodings.next(), encodings.next()) {
        (None, None) => length.is_some_and(|n| n > 0),
        (Some(value), None) => {
            !headers.contains_key(header::CONTENT_LENGTH)
                && length.is_none()
                && value.as_bytes().eq_ignore_ascii_case(b"chunked")
        }
        _ => false,
    };
    if (response.status() == 200 && headers.contains_key(header::CONTENT_RANGE))
        || headers
            .get_all(header::CONTENT_ENCODING)
            .iter()
            .any(|v| !v.as_bytes().eq_ignore_ascii_case(b"identity"))
        || !framed
    {
        return Err(Error::Incomplete);
    }
    if length.is_some_and(|n| n > limit) {
        return Err(Error::Capacity);
    }
    let mut received = 0;
    while let Some(chunk) = response.chunk().await.map_err(body_error)? {
        for block in chunk.chunks(64 * 1024) {
            if length.is_some_and(|n| block.len() as u64 > n - received) {
                return Err(Error::Incomplete);
            }
            if block.len() as u64 > limit - received {
                return Err(Error::Capacity);
            }
            accept(block)?;
            received += block.len() as u64;
        }
    }
    if length.is_some_and(|n| n != received) {
        return Err(Error::BodyInterrupted);
    }
    if received == 0 {
        return Err(Error::Incomplete);
    }
    Ok(received)
}
