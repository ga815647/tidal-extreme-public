use super::routing::{Admission, Request};
use super::{Attempt, Error, Event, Prefix, Source, Worker};
use playback_session::route_policy::Probe;
use std::sync::Arc;

impl Prefix {
    /// Reconfirm the exact candidate after the previous attempt has exited.
    /// Retain this prefix only within a single authorized selection.
    pub fn candidate(&self, source: &Source<'_>, limit: u64) -> Option<Probe> {
        match source {
            Source::Flac(url) => self.file.as_ref()?.candidate(url, limit),
            Source::Dash(plan) => self.dash.as_ref()?.candidate(plan, limit),
        }
    }
}

impl Admission {
    /// Borrows the same exclusive prefix as receive. The result counts only
    /// newly reusable bytes, excluding any DASH initialization. Even when a
    /// probe fills the final gap, only receive can release complete media.
    pub async fn probe(
        self: &Arc<Self>,
        worker: &Worker,
        request: Request<'_>,
        prefix: &mut Prefix,
        probe: Probe,
        observe: impl Fn(Event) + Sync,
    ) -> Result<u64, Error> {
        let Request {
            source,
            limit,
            expires,
            cancel,
        } = request;
        let attempt = Attempt {
            limit,
            checkpoint: None,
            cancel,
            expires,
            observe: &observe,
        };
        attempt.check()?;
        self.check()?;
        if prefix.candidate(&source, limit) != Some(probe) {
            return Err(Error::Source);
        }
        let scoped = Worker {
            client: worker.client.clone(),
            fixed_warp: worker.fixed_warp,
            dash_width: worker.dash_width,
            admission: self.clone(),
        };
        let transfer = async {
            match (source, probe) {
                (Source::Flac(url), Probe::StrongRange { length, .. }) => {
                    let file = prefix.file.as_mut().ok_or(Error::Source)?;
                    scoped.probe_range(url, file, length, &attempt).await
                }
                (Source::Dash(plan), Probe::NextPiece { sequence, .. }) => {
                    scoped
                        .probe_piece(plan, prefix, sequence, limit, &attempt)
                        .await
                }
                _ => Err(Error::Source),
            }
        };
        tokio::select! {
            biased;
            _ = cancel.cancelled() => Err(Error::Cancelled),
            _ = tokio::time::sleep_until(expires) => Err(Error::Expired),
            result = transfer => {
                attempt.check()?;
                result
            }
        }
    }
}
