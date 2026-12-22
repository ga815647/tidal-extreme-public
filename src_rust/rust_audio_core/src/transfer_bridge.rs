//! Blocking ABI for a session's serialized non-real-time worker.
//! The account owns the route and admission gate. Prefixes never cross calls.
use playback_session::{route_policy as policy, source::MediaRoute, transfer as t, ObjectId};
use serde_json::Value;
use std::{
    fs::File,
    io::{Seek, Write},
    os::fd::{AsRawFd, FromRawFd, IntoRawFd},
    panic::{catch_unwind, AssertUnwindSafe},
    sync::atomic::{AtomicU64, Ordering::Relaxed},
    time::Duration,
};
use tidal_transfer::{
    driver::{Dispatch, Routes},
    AdmissionPoint, CancellationToken, Checkpoint, DashManifest, Event, Source,
};
use tokio::{
    runtime::{Builder, Runtime},
    sync::watch,
    time::Instant,
};

const INVALID: i32 = -1;
const CANCELLED: i32 = -2;
const NETWORK: i32 = -3;
const EXPIRED: i32 = -4;
const IO: i32 = -5;
const INIT_MAX: usize = 128 * 1024;
const MAX_JSON: usize = 1024 * 1024;

// Negative cancels. 0 is prefetch, 1 is now selected. Callback never escapes fetch.
// Total charge, contiguous progress, then occupied payload already in headroom.
type Poll = extern "C" fn(u64, u64, u64) -> i32;
// The fourth value is the advertised FLAC byte count, zero if unknown.
// DASH already has the exact number of media fragments in the manifest.
type ProgressPoll = extern "C" fn(u64, u64, u64, u64) -> i32;

#[repr(C)]
#[derive(Default)]
pub struct Receipt {
    attempts: u64,
    received_bytes: u64,
    encoded_bytes: u64,
    peak_bytes: u64,
}

pub struct Owner {
    runtime: Runtime,
    routes: Routes,
    route: MediaRoute,
}

#[no_mangle]
pub extern "C" fn rac_transfer_abi_version() -> u32 {
    2
}

/// # Safety
/// proxy points to len readable bytes for this call only. Empty selects direct.
#[no_mangle]
pub unsafe extern "C" fn rac_transfer_new(proxy: *const u8, len: usize) -> *mut Owner {
    catch_unwind(|| {
        if len > 128 || (len > 0 && proxy.is_null()) {
            return None;
        }
        let proxy = if len == 0 {
            None
        } else {
            Some(std::str::from_utf8(std::slice::from_raw_parts(proxy, len)).ok()?)
        };
        let route = if proxy.is_some() {
            MediaRoute::Warp
        } else {
            MediaRoute::Direct
        };
        let runtime = Builder::new_current_thread().enable_all().build().ok()?;
        let routes = Routes::new(proxy.is_none(), proxy).ok()?;
        Some(Box::into_raw(Box::new(Owner {
            runtime,
            routes,
            route,
        })))
    })
    .ok()
    .flatten()
    .unwrap_or(std::ptr::null_mut())
}

/// # Safety
/// Exclusive live owner, only between synchronous calls. The optional ABI 2
/// extension leaves the current width and both routes intact on failure.
#[no_mangle]
pub unsafe extern "C" fn rac_transfer_set_width(owner: *mut Owner, width: u32) -> i32 {
    catch_unwind(AssertUnwindSafe(|| {
        let Some(owner) = owner.as_mut() else {
            return INVALID;
        };
        owner
            .routes
            .set_dash_width(width as usize)
            .map_or(INVALID, |_| 0)
    }))
    .unwrap_or(INVALID)
}

/// # Safety
/// Once per owner, after the last synchronous fetch has returned.
#[no_mangle]
pub unsafe extern "C" fn rac_transfer_free(owner: *mut Owner) {
    if !owner.is_null() {
        let _ = catch_unwind(AssertUnwindSafe(|| drop(Box::from_raw(owner))));
    }
}

/// # Safety
/// Exclusive live owner, bounded readable buffers, writable non-aliasing receipt,
/// live callback on this same thread. Caller owns the fd only on a nonnegative return.
#[no_mangle]
pub unsafe extern "C" fn rac_transfer_fetch(
    owner: *mut Owner,
    data: *const u8,
    len: usize,
    poll: Option<Poll>,
    initial: *const u8,
    initial_len: usize,
    receipt: *mut Receipt,
) -> i32 {
    let Some(poll) = poll else {
        return INVALID;
    };
    fetch_ffi(
        owner,
        data,
        len,
        |a, b, c, _| poll(a, b, c),
        initial,
        initial_len,
        receipt,
    )
}

/// # Safety
/// Same ownership and callback lifetime as rac_transfer_fetch. Never retain
/// the callback or interpret an allocation budget as a content length.
#[no_mangle]
pub unsafe extern "C" fn rac_transfer_fetch_progress(
    owner: *mut Owner,
    data: *const u8,
    len: usize,
    poll: Option<ProgressPoll>,
    initial: *const u8,
    initial_len: usize,
    receipt: *mut Receipt,
) -> i32 {
    let Some(poll) = poll else {
        return INVALID;
    };
    fetch_ffi(
        owner,
        data,
        len,
        |a, b, c, d| poll(a, b, c, d),
        initial,
        initial_len,
        receipt,
    )
}

unsafe fn fetch_ffi(
    owner: *mut Owner,
    data: *const u8,
    len: usize,
    poll: impl Fn(u64, u64, u64, u64) -> i32 + Sync,
    initial: *const u8,
    initial_len: usize,
    receipt: *mut Receipt,
) -> i32 {
    if owner.is_null()
        || data.is_null()
        || len == 0
        || len > MAX_JSON
        || receipt.is_null()
        || initial_len > INIT_MAX
        || (initial_len > 0 && initial.is_null())
    {
        return INVALID;
    }
    catch_unwind(AssertUnwindSafe(|| {
        let initialization =
            (initial_len > 0).then(|| std::slice::from_raw_parts(initial, initial_len));
        let mut result = Receipt::default();
        let file = fetch(
            &mut *owner,
            std::slice::from_raw_parts(data, len),
            poll,
            initialization,
            &mut result,
        )?;
        receipt.write(result);
        Ok(file.into_raw_fd())
    }))
    .unwrap_or(Err(INVALID))
    .unwrap_or_else(|code| code)
}

fn fetch(
    owner: &mut Owner,
    data: &[u8],
    poll: impl Fn(u64, u64, u64, u64) -> i32 + Sync,
    initialization: Option<&[u8]>,
    receipt: &mut Receipt,
) -> Result<File, i32> {
    let request: Value = serde_json::from_slice(data).map_err(|_| INVALID)?;
    let field = |name: &str| {
        request[name]
            .as_str()
            .filter(|s| !s.trim().is_empty() && s.len() <= 16384)
            .ok_or(INVALID)
    };
    let number = |name: &str| request[name].as_u64().ok_or(INVALID);
    let single = request["single"].as_bool().ok_or(INVALID)?;
    let ttl = number("ttl_ms")?;
    if !(1..=600_000).contains(&ttl) {
        return Err(EXPIRED);
    }
    let now = Instant::now();
    let admit_until = now + Duration::from_millis(ttl);
    let receive_expires = match request.get("source_ttl_ms") {
        // Legacy descriptors have one deadline for dispatch and receive.
        None => Some(admit_until),
        Some(Value::Null) if single => None,
        Some(value) => {
            let ms = value.as_u64().filter(|&ms| ms >= ttl).ok_or(INVALID)?;
            Some(now.checked_add(Duration::from_millis(ms)).ok_or(INVALID)?)
        }
    };
    let limit = number("limit")?;
    if !(1..=3 * 1024 * 1024 * 1024).contains(&limit) {
        return Err(INVALID);
    }
    let mut timeline = Vec::new();
    let source = match field("kind")? {
        "file" if initialization.is_none() => Source::Flac(field("url")?),
        "dash" => {
            let segments = request["timeline"].as_array().ok_or(INVALID)?;
            if !(1..=20_000).contains(&segments.len())
                || !matches!(field("codec")?, "FLAC" | "AAC")
                || (field("codec")? == "AAC" && !single)
            {
                return Err(INVALID);
            }
            for segment in segments {
                let [tick, duration] = segment.as_array().ok_or(INVALID)?.as_slice() else {
                    return Err(INVALID);
                };
                timeline.push((
                    tick.as_u64().ok_or(INVALID)?,
                    duration.as_u64().ok_or(INVALID)?,
                ));
            }
            Source::Dash(DashManifest {
                initialization: field("initialization")?,
                media_template: field("media")?,
                start: number("start")?,
                representation: field("representation")?,
                codec: field("codec")?,
                timescale: number("timescale")?,
                timeline: &timeline,
            })
        }
        _ => return Err(INVALID),
    };
    let media = t::Media {
        object: ObjectId(1),
        limit,
        assembly: limit,
    };
    let mut scheduler = t::Scheduler::new(8000);
    let mut plan = t::Plan {
        available: limit * 2,
        ..Default::default()
    };
    match poll(0, 0, 0, 0) {
        0 => plan.next = Some(media),
        1 => plan.target = Some((media, t::Selection::Manual)),
        _ => return Err(CANCELLED),
    }
    let effects = scheduler.apply(owner.routes.now_ms(), t::Event::PlanChanged(plan));
    let [start @ t::Effect::Start(..)] = effects.as_slice() else {
        return Err(INVALID);
    };
    let cancel = CancellationToken::new();
    let (_online, online) = watch::channel(true);
    let (promote, promoted) = watch::channel(None);
    let job = Dispatch {
        start: *start,
        source,
        expires: admit_until,
        cancel: &cancel,
        online,
        promote: Some(promoted),
        // Never replay one-shot media. Reusable grants can retry on the
        // configured route without racing another download or changing paths.
        mode: if single {
            policy::Mode::Fixed(owner.route)
        } else {
            policy::Mode::Pinned(owner.route)
        },
        limits: policy::Limits {
            cooldown_ms: 1000,
            max_switches: 0,
            max_retries: if single { 0 } else { 2 },
        },
    };
    let received = AtomicU64::new(0);
    let progress = AtomicU64::new(0);
    let length = AtomicU64::new(0);
    let attempts = AtomicU64::new(0);
    let peak = AtomicU64::new(0);
    let check = |charge: u64, occupied: u64| {
        peak.fetch_max(charge, Relaxed);
        match poll(
            charge,
            progress.load(Relaxed),
            occupied,
            length.load(Relaxed),
        ) {
            0 => true,
            1 => {
                promote.send_if_modified(|v| {
                    if v.is_none() {
                        *v = Some(t::Selection::Manual);
                        true
                    } else {
                        false
                    }
                });
                true
            }
            _ => {
                cancel.cancel();
                false
            }
        }
    };
    // Only opted-in callers interpret 1 as an offer-clock check. No actual
    // reservation can be less than two bytes (payload plus sink).
    let dispatch = u64::from(request["check_dispatch"] == true);
    let admit = |point| match point {
        AdmissionPoint::Dispatch => {
            attempts.fetch_add(1, Relaxed);
            check(dispatch, 0)
        }
        AdmissionPoint::Reopen => check(dispatch, 0),
        AdmissionPoint::Request => check(0, 0),
        // Unknown-length reallocations can temporarily own old + new.
        AdmissionPoint::Allocate { reserved, occupied } => check(reserved * 2, occupied),
    };
    let observe = |event| match event {
        Event::Received { bytes, total, .. } => {
            received.fetch_add(bytes, Relaxed);
            if matches!(source, Source::Flac(_)) {
                length.store(total.unwrap_or(0), Relaxed);
            }
        }
        Event::Restart { .. } => {
            progress.store(0, Relaxed);
            length.store(0, Relaxed);
        }
        Event::Contiguous { bytes, sequence } => {
            let done = match source {
                Source::Flac(_) => bytes,
                Source::Dash(d) => sequence.map_or(0, |n| n - d.start + 1),
            };
            progress.store(done, Relaxed);
            check(0, 0);
        }
        _ => {}
    };
    let result = owner
        .runtime
        .block_on(async {
            let download = owner.routes.download_checked(
                &mut scheduler,
                job,
                observe,
                Some(Checkpoint {
                    admit: &admit,
                    initialization,
                    receive_expires,
                }),
            );
            tokio::pin!(download);
            loop {
                tokio::select! {
                    biased;
                    result=&mut download=> break result,
                    _=tokio::time::sleep(Duration::from_millis(40))=>{check(0, 0);}
                }
            }
        })
        .map_err(|failure| match failure {
            policy::Failure::RefreshSource => EXPIRED,
            policy::Failure::Cancelled => CANCELLED,
            policy::Failure::Fatal => INVALID,
            policy::Failure::Unavailable | policy::Failure::Transient | policy::Failure::RetryLimit => {
                eprintln!(
                    "[media-transfer] failure={failure:?} attempts={} single={single} contiguous={} received={}",
                    attempts.load(Relaxed), progress.load(Relaxed), received.load(Relaxed)
                );
                NETWORK
            }
        })?;
    if result.parts.len() != timeline.len() + 1 {
        return Err(INVALID);
    }
    let authorized = |charge, occupied| {
        receive_expires.is_none_or(|at| Instant::now() < at) && check(charge, occupied)
    };
    if matches!(source, Source::Dash(_)) {
        // Part zero is the initialization, checked by the SDK adapter. A
        // successful HTTP response is not proof of a complete media segment.
        for (index, part) in result.parts[1..].iter().enumerate() {
            if index % 32 == 0 && !authorized(0, 0) {
                return Err(CANCELLED);
            }
            validate_fragment(part)?;
        }
    }
    let (file, bytes) = publish(&result.parts, limit, authorized)?;
    receipt.attempts = attempts.load(Relaxed);
    receipt.received_bytes = received.load(Relaxed);
    receipt.encoded_bytes = bytes;
    receipt.peak_bytes = peak.load(Relaxed);
    Ok(file)
}

/// Read one explicitly bounded ISO BMFF box in place. A zero size extends
/// to end-of-file, which is unsafe when concatenating separate responses.
fn take_box<'a>(input: &mut &'a [u8]) -> Result<(&'a [u8], &'a [u8]), i32> {
    let header = input.get(..8).ok_or(INVALID)?;
    let kind = &header[4..8];
    let (size, offset) = match u32::from_be_bytes(header[..4].try_into().unwrap()) {
        1 => {
            let large = input.get(8..16).ok_or(INVALID)?;
            let size = u64::from_be_bytes(large.try_into().unwrap());
            (usize::try_from(size).map_err(|_| INVALID)?, 16)
        }
        size => (size as usize, 8),
    };
    let body = input.get(offset..size).ok_or(INVALID)?;
    *input = &input[size..];
    Ok((kind, body))
}

// Only count bytes provable from this fragment. An absent size can depend
// on trex in the initialization. We do not resolve offsets or decode FLAC.
fn track_default_size(body: &[u8]) -> Result<u32, i32> {
    let flags = u32::from_be_bytes(body.get(..4).ok_or(INVALID)?.try_into().unwrap());
    // After track_ID: 64-bit base offset, then 32-bit description index,
    // duration, size and flags, in that order.
    let size_at = 8 + 8 * (flags & 1) as usize + 4 * (flags & 0x0a).count_ones() as usize;
    if body.len() < size_at + 4 * (flags & 0x30).count_ones() as usize {
        return Err(INVALID);
    }
    Ok(if flags & 0x10 != 0 {
        u32::from_be_bytes(body[size_at..size_at + 4].try_into().unwrap())
    } else {
        0
    })
}

fn run_bytes(body: &[u8], default_size: u32) -> Result<(u32, u64), i32> {
    let header = body.get(..8).ok_or(INVALID)?;
    let flags = u32::from_be_bytes(header[..4].try_into().unwrap());
    let count = u32::from_be_bytes(header[4..].try_into().unwrap());
    let start = 8 + 4 * (flags & 0x005).count_ones() as usize;
    let stride = 4 * (flags & 0xf00).count_ones() as usize;
    let len = stride.checked_mul(count as usize).ok_or(INVALID)?;
    let table = body
        .get(start..)
        .and_then(|s| s.get(..len))
        .ok_or(INVALID)?;
    // A run has at most u32::MAX samples of at most u32::MAX bytes each.
    let bytes = if flags & 0x200 == 0 {
        u64::from(count) * u64::from(default_size)
    } else {
        // Only duration, when present, precedes the per-sample size.
        let offset = if flags & 0x100 != 0 { 4 } else { 0 };
        table
            .chunks_exact(stride)
            .map(|sample| {
                let size = sample[offset..offset + 4].try_into().unwrap();
                u64::from(u32::from_be_bytes(size))
            })
            .sum()
    };
    Ok((count, bytes))
}

fn validate_track_fragment(mut traf: &[u8]) -> Result<u64, i32> {
    let mut default_size = None;
    let mut required = 0u64;
    let mut samples = false;
    while !traf.is_empty() {
        let (kind, body) = take_box(&mut traf)?;
        match kind {
            b"tfhd" if default_size.is_none() => default_size = Some(track_default_size(body)?),
            b"trun" => {
                let (count, bytes) = run_bytes(body, default_size.ok_or(INVALID)?)?;
                required = required.checked_add(bytes).ok_or(INVALID)?;
                samples |= count != 0;
            }
            b"tfhd" => return Err(INVALID),
            _ => {}
        }
    }
    samples.then_some(required).ok_or(INVALID)
}

fn validate_movie_fragment(mut moof: &[u8]) -> Result<u64, i32> {
    let mut header = false;
    let mut track = false;
    let mut required = 0u64;
    while !moof.is_empty() {
        let (kind, body) = take_box(&mut moof)?;
        match kind {
            b"mfhd" if !header && body.len() >= 8 => header = true,
            b"traf" if header => {
                required = required
                    .checked_add(validate_track_fragment(body)?)
                    .ok_or(INVALID)?;
                track = true;
            }
            b"mfhd" | b"traf" => return Err(INVALID),
            _ => {}
        }
    }
    track.then_some(required).ok_or(INVALID)
}

fn validate_fragment(mut part: &[u8]) -> Result<(), i32> {
    let mut remaining = None;
    while !part.is_empty() {
        let (kind, body) = take_box(&mut part)?;
        match kind {
            // Each moof needs its own nonempty payload before the next moof.
            b"moof" if remaining.unwrap_or(0) == 0 => {
                remaining = Some(validate_movie_fragment(body)?.max(1));
            }
            b"mdat" if !body.is_empty() => {
                let need = remaining.as_mut().ok_or(INVALID)?;
                *need = need.saturating_sub(body.len() as u64);
            }
            b"styp" | b"sidx" | b"ssix" | b"emsg" | b"prft" | b"free" | b"skip" | b"uuid"
            | b"mfra" => {}
            _ => return Err(INVALID),
        }
    }
    (remaining == Some(0)).then_some(()).ok_or(INVALID)
}

fn publish(
    parts: &[Vec<u8>],
    limit: u64,
    admit: impl Fn(u64, u64) -> bool,
) -> Result<(File, u64), i32> {
    let bytes: u64 = parts.iter().map(|p| p.len() as u64).sum();
    let reserved: u64 = parts.iter().map(|p| p.capacity() as u64).sum();
    if bytes == 0 || reserved > limit || parts.iter().any(Vec::is_empty) {
        return Err(INVALID);
    }
    if !admit(reserved + bytes, bytes) {
        return Err(CANCELLED);
    }
    let fd = unsafe {
        libc::memfd_create(
            c"tidal-transfer".as_ptr(),
            libc::MFD_CLOEXEC | libc::MFD_ALLOW_SEALING,
        )
    };
    if fd < 0 {
        return Err(IO);
    }
    let mut file = unsafe { File::from_raw_fd(fd) };
    let mut copied = 0;
    for block in parts.iter().flat_map(|part| part.chunks(1024 * 1024)) {
        if !admit(reserved + bytes, bytes + copied) {
            return Err(CANCELLED);
        }
        file.write_all(block).map_err(|_| IO)?;
        copied += block.len() as u64;
    }
    file.rewind().map_err(|_| IO)?;
    let seals = libc::F_SEAL_WRITE | libc::F_SEAL_GROW | libc::F_SEAL_SHRINK | libc::F_SEAL_SEAL;
    if unsafe { libc::fcntl(file.as_raw_fd(), libc::F_ADD_SEALS, seals) } < 0 {
        return Err(IO);
    }
    if !admit(0, 0) {
        return Err(CANCELLED);
    }
    Ok((file, bytes))
}

#[cfg(test)]
mod fragment_tests {
    use super::*;

    fn atom(kind: &[u8; 4], body: &[u8]) -> Vec<u8> {
        let size = (8 + body.len()) as u32;
        [&size.to_be_bytes()[..], kind, body].concat()
    }

    fn movie(run: &[u8]) -> Vec<u8> {
        let mut track = atom(b"tfhd", &[0, 2, 0, 0, 0, 0, 0, 1]);
        track.extend(atom(b"trun", run));
        let mut body = atom(b"mfhd", &[0, 0, 0, 0, 0, 0, 0, 1]);
        body.extend(atom(b"traf", &track));
        atom(b"moof", &body)
    }

    fn words(values: &[u32]) -> Vec<u8> {
        values.iter().flat_map(|v| v.to_be_bytes()).collect()
    }

    fn track(header: &[u32], runs: &[&[u32]]) -> Vec<u8> {
        let mut body = atom(b"tfhd", &words(header));
        for run in runs {
            body.extend(atom(b"trun", &words(run)));
        }
        atom(b"traf", &body)
    }

    fn tracks(items: &[Vec<u8>]) -> Vec<u8> {
        let mut body = atom(b"mfhd", &words(&[0, 1]));
        body.extend(items.concat());
        atom(b"moof", &body)
    }

    #[test]
    fn requires_all_flagged_tfhd_fields() {
        for (flag, fields) in [(1, 2), (2, 1), (8, 1), (16, 1), (32, 1), (0x3b, 6)] {
            let mut header = vec![flag, 1];
            for present in 0..=fields {
                let moof = tracks(&[track(&header, &[&[0, 1]])]);
                let part = [moof, atom(b"mdat", &[7])].concat();
                assert_eq!(validate_fragment(&part).is_ok(), present == fields);
                header.push(1);
            }
        }
    }

    #[test]
    fn requires_declared_run_sizes_even_with_well_framed_mdat() {
        let part = [movie(&words(&[0x200, 1, 3])), atom(b"mdat", &[7])].concat();
        assert_eq!(validate_fragment(&part), Err(INVALID));
        // Offset, first flags, duration, size, composition offset.
        let run = [0xb05, 2, 50, 60, 80, 1, 90, 80, 2, 90];
        for n in 2..=run.len() {
            let part = [movie(&words(&run[..n])), atom(b"mdat", &[7; 3])].concat();
            assert_eq!(validate_fragment(&part).is_ok(), n == run.len());
        }
        let short = [movie(&words(&run)), atom(b"mdat", &[7; 2])].concat();
        assert_eq!(validate_fragment(&short), Err(INVALID));
    }

    #[test]
    fn totals_runs_and_tracks_with_local_defaults_and_explicit_overrides() {
        let first = track(&[0x02003a, 1, 1, 100, 3, 0], &[&[0, 2], &[0x200, 1, 1]]);
        let second = track(&[0x020010, 2, 2], &[&[0, 1]]);
        let moof = tracks(&[first, second]);
        // 2 * 3 + 1 + 2 bytes, allowed to span multiple mdat boxes.
        for size in [4, 5] {
            let part = [
                moof.clone(),
                atom(b"mdat", &[7; 4]),
                atom(b"mdat", &vec![7; size]),
            ]
            .concat();
            assert_eq!(validate_fragment(&part).is_ok(), size == 5);
        }
    }

    #[test]
    fn never_borrows_payload_or_track_defaults_across_movies() {
        let first = tracks(&[track(&[0x020010, 1, 4], &[&[0, 1]])]);
        let second = tracks(&[track(&[0x020010, 1, 2], &[&[0, 1]])]);
        for (a, b) in [(4, 2), (3, 3), (5, 1)] {
            let part = [
                first.clone(),
                atom(b"mdat", &vec![7; a]),
                second.clone(),
                atom(b"mdat", &vec![7; b]),
            ]
            .concat();
            assert_eq!(validate_fragment(&part).is_ok(), a == 4);
        }
    }

    #[test]
    fn rejects_impossible_counts_without_iterating_or_wrapping() {
        let run = [0, u32::MAX];
        // The first two runs require 2^64 - 1 bytes, the last adds one.
        let first = track(&[0x020010, 1, u32::MAX], &[&run]);
        let second = track(&[0x020010, 2, 2], &[&run, &[0x200, 1, 1]]);
        let part = [tracks(&[first, second]), atom(b"mdat", &[7])].concat();
        assert_eq!(validate_fragment(&part), Err(INVALID));
        let bad = [movie(&words(&[0xf00, u32::MAX])), atom(b"mdat", &[7])].concat();
        assert_eq!(validate_fragment(&bad), Err(INVALID));
    }

    #[test]
    fn accepts_framed_index_and_extended_size_data() {
        let mut part = atom(b"sidx", &[0; 24]);
        part.extend(movie(&[0, 0, 0, 0, 0, 0, 0, 1]));
        part.extend(1u32.to_be_bytes());
        part.extend(b"mdat");
        part.extend(17u64.to_be_bytes());
        part.push(7);
        assert_eq!(validate_fragment(&part), Ok(()));
        part.pop();
        assert_eq!(validate_fragment(&part), Err(INVALID));
    }

    #[test]
    fn rejects_missing_empty_or_truncated_fragment_boxes() {
        let moof = movie(&[0, 0, 0, 0, 0, 0, 0, 1]);
        let mdat = atom(b"mdat", &[7]);
        let mut broken = moof.clone();
        broken[8..12].copy_from_slice(&u32::MAX.to_be_bytes());
        for part in [
            mdat.clone(),
            moof.clone(),
            [moof.clone(), atom(b"mdat", &[])].concat(),
            [moof.clone(), mdat.clone(), moof.clone()].concat(),
            [moof.clone(), mdat.clone(), vec![0]].concat(),
            [moof, b"\0\0\0\0mdatX".to_vec()].concat(),
            [broken, mdat.clone()].concat(),
            [atom(b"moof", &[]), mdat.clone()].concat(),
            [movie(&[0; 8]), mdat.clone()].concat(),
            // A trun declaring sample sizes must have room for them.
            [movie(&[0, 0, 2, 0, 0, 0, 0, 1]), mdat].concat(),
        ] {
            assert_eq!(validate_fragment(&part), Err(INVALID));
        }
    }
}
