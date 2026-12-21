//! Control-thread ABI v1. The host owns one opaque handle and serializes every
//! call including destruction. Never invoke on an output/USB callback. No
//! callbacks, I/O, PCM pointers or file descriptors cross this boundary.
//! Each successful query returns independently owned JSON. Release exactly
//! once with rac_free_string, even after destroying the session.
use playback_session::*;
use std::ffi::{c_char, CString};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::{ptr, slice};

const MAX_TRACKS: usize = 65536;
const RESTORE: u32 = 31;
const APPEND_FLAGS: u32 = 38;
const INSERT_NEXT: u32 = 39;

// A panic may leave a partially applied transition. Revoke the session and
// fail closed so no subsequent work can bind to an ambiguous generation.
type Handle = Option<Session>;

#[no_mangle]
pub extern "C" fn rac_session_abi_version() -> u32 {
    1
}

#[no_mangle]
pub extern "C" fn rac_session_policy_version() -> u32 {
    API_VERSION
}

#[no_mangle]
pub extern "C" fn rac_session_new() -> *mut Handle {
    Box::into_raw(Box::new(Some(Session::default())))
}

#[no_mangle]
pub extern "C" fn rac_session_new_interactive() -> *mut Handle {
    Box::into_raw(Box::new(Some(Session::interactive())))
}

/// # Safety
/// Pass null or a unique live handle from rac_session_new exactly once.
#[no_mangle]
pub unsafe extern "C" fn rac_session_free(session: *mut Handle) {
    if !session.is_null() {
        unsafe { drop(Box::from_raw(session)) }
    }
}

fn binding(request: u64, generation: u64) -> Binding {
    Binding {
        request_id: RequestId(request),
        generation: Generation(generation),
    }
}

/// # Safety
/// The session must be null or live and serialized by the host.
#[no_mangle]
pub unsafe extern "C" fn rac_session_can_load(
    session: *const Handle,
    request: u64,
    generation: u64,
) -> i32 {
    unsafe { session.as_ref() }
        .and_then(Option::as_ref)
        .is_some_and(|s| s.can_load(binding(request, generation))) as i32
}

/// # Safety
/// The session must be null or live and serialized by the host.
#[no_mangle]
pub unsafe extern "C" fn rac_session_can_control(
    session: *const Handle,
    request: u64,
    generation: u64,
) -> i32 {
    unsafe { session.as_ref() }
        .and_then(Option::as_ref)
        .is_some_and(|s| s.can_control(binding(request, generation))) as i32
}

/// Tag 0 reads the snapshot. All other tags return one transition. Invalid
/// payloads return a null pointer before mutation. A failed session returns
/// the owned JSON literal null. Empty argv may use a null pointer.
///
/// # Safety
/// Pass null or a live, exclusively borrowed handle. For nonzero count, argv
/// must reference count aligned u64s readable for this call only.
#[no_mangle]
pub unsafe extern "C" fn rac_session_apply(
    session: *mut Handle,
    tag: u32,
    argv: *const u64,
    count: usize,
) -> *mut c_char {
    let Some(handle) = (unsafe { session.as_mut() }) else {
        return ptr::null_mut();
    };
    let max_args = match tag {
        RESTORE => 5 + 3 * MAX_TRACKS,
        APPEND_FLAGS | INSERT_NEXT => 3 + 2 * MAX_TRACKS,
        _ => MAX_TRACKS + 3,
    };
    if count > max_args || (count != 0 && argv.is_null()) {
        return ptr::null_mut();
    }
    let args = if count == 0 {
        &[]
    } else {
        unsafe { slice::from_raw_parts(argv, count) }
    };
    let failed = || CString::new("null").unwrap().into_raw();
    let Some(session) = handle.as_mut() else {
        return failed();
    };
    let result = catch_unwind(AssertUnwindSafe(|| {
        let json = if tag == 0 && args.is_empty() {
            snapshot_json(session.snapshot())
        } else {
            let input = parse(tag, args)?;
            if let Input::Append(key, tracks)
            | Input::AppendFlags(key, tracks, _)
            | Input::InsertNext(key, tracks, _) = &input
            {
                // Preserve selection conflicts before enforcing ABI capacity.
                let state = session.snapshot();
                let pending_conflict = state
                    .pending
                    .is_some_and(|p| tag == INSERT_NEXT || p.queue_key().version != key.version);
                if !pending_conflict
                    && state.queue.is_some_and(|q| {
                        q.key() == *key && q.rows().len() + tracks.len() > MAX_TRACKS
                    })
                {
                    return None;
                }
            }
            transition_json(session.apply(input))
        };
        Some(CString::new(json).expect("only enum literals and numbers"))
    }));
    match result {
        Ok(json) => json.map_or(ptr::null_mut(), CString::into_raw),
        Err(_) => {
            *handle = None;
            failed()
        }
    }
}

fn key(version: &u64, cursor: &u64) -> Option<QueueKey> {
    Some(QueueKey {
        version: QueueVersion(*version),
        cursor: (*cursor).try_into().ok()?,
    })
}

fn tracks(ids: &[u64]) -> Option<Vec<TrackId>> {
    (ids.len() <= MAX_TRACKS).then(|| ids.iter().copied().map(TrackId).collect())
}

fn playable_flags(flags: &[u64], count: usize) -> Option<Vec<bool>> {
    (flags.len() == count && flags.iter().all(|&flag| flag <= 1))
        .then(|| flags.iter().map(|&flag| flag == 1).collect())
}

fn repeat_mode(code: u64) -> Option<Repeat> {
    match code {
        0 => Some(Repeat::Off),
        1 => Some(Repeat::One),
        2 => Some(Repeat::All),
        _ => None,
    }
}

// Tags and argument order are stable, mirrored by _rust/session.py.
// Exhaustive slice patterns reject trailing arguments and missing guards.
fn parse(tag: u32, args: &[u64]) -> Option<Input> {
    use Input::*;
    let index = |n: &u64| usize::try_from(*n).ok();
    Some(match (tag, args) {
        (1, [cursor, ids @ ..]) => Play(tracks(ids)?, index(cursor)?),
        (2, [v, c, cursor, ids @ ..]) => Replace(key(v, c)?, tracks(ids)?, index(cursor)?),
        (3, [v, c, ids @ ..]) => Append(key(v, c)?, tracks(ids)?),
        (4, [v, c, src, dst]) => Reorder(key(v, c)?, index(src)?, index(dst)?),
        (5, [v, c, i]) => Remove(key(v, c)?, index(i)?),
        (6, [v, c, i]) => Jump(key(v, c)?, index(i)?),
        (7, [v, c, i]) => LegacyJump(key(v, c)?, index(i)?),
        (8, [r, g]) => Next(binding(*r, *g)),
        (9, [r, g]) => Previous(binding(*r, *g)),
        (10, [kind, r, g, cmd @ ..]) => {
            let target = match (*kind, *g) {
                (0, _) => Target::Output(binding(*r, *g)),
                (1, 0) => Target::Pending(RequestId(*r)),
                (2, 0) => Target::Rejected(RequestId(*r)),
                _ => return None,
            };
            let command = match cmd {
                [0] => Command::Next,
                [1] => Command::Previous,
                [2] => Command::Stop,
                [3] => Command::Pause,
                [4] => Command::Resume,
                [5, frame] => Command::Seek(*frame),
                _ => return None,
            };
            Transport(target, command)
        }
        (11, [r, g, frame]) => Controlled(binding(*r, *g), *frame),
        (12, [mode]) => SetRepeat(repeat_mode(*mode)?),
        (13, [v, c]) => Shuffle(key(v, c)?, None),
        (13, [v, c, order @ ..]) if order.len() <= MAX_TRACKS => Shuffle(
            key(v, c)?,
            Some(order.iter().map(index).collect::<Option<_>>()?),
        ),
        (14, [r, g]) => Prefetch(binding(*r, *g)),
        (15, []) => Stop,
        (16, []) => Relogin,
        (17, [o]) => Downloaded(ObjectId(*o)),
        (18, [o]) => DownloadFailed(ObjectId(*o)),
        (19, [r]) => Decoded(RequestId(*r)),
        (20, [r, rate, frames]) => PcmReady(
            RequestId(*r),
            Pcm {
                sample_rate: (*rate).try_into().ok()?,
                frames: *frames,
            },
        ),
        (21, [r]) => DecodeFailed(RequestId(*r)),
        (22, [r, g]) => Loaded(binding(*r, *g)),
        (23, [r, g, rate]) => LoadedAtRate(binding(*r, *g), (*rate).try_into().ok()?),
        (24, [r, g, n]) => Frames(binding(*r, *g), *n),
        (25, [r, g]) => OutputFailed(binding(*r, *g)),
        (26, [r, g]) => DeviceLost(binding(*r, *g)),
        (27, [r, g]) => Stopped(binding(*r, *g)),
        (28, [r, g]) => Ended(binding(*r, *g)),
        (29, [r, g]) => WatchdogEnd(binding(*r, *g)),
        (30, [r]) => CapacityFailed(RequestId(*r)),
        (32, [r]) => NoLossless(RequestId(*r)),
        (33, [r]) => SourceFailed(RequestId(*r)),
        (34, [o]) => PrefetchDeferred(ObjectId(*o)),
        (35, [r]) => RouteFailed(RequestId(*r)),
        (36, [r]) => TrackUnavailable(RequestId(*r)),
        (37, [r]) => InvalidRecording(RequestId(*r)),
        // Tag 3 consumes all trailing values as IDs. A separate tag makes a
        // mixed batch fail closed on older hosts without changing tag 3.
        (APPEND_FLAGS | INSERT_NEXT, [v, c, count, values @ ..]) => {
            let count = index(count)?;
            if count > MAX_TRACKS || values.len() != 2 * count {
                return None;
            }
            let (ids, flags) = values.split_at(count);
            let event = if tag == INSERT_NEXT {
                InsertNext
            } else {
                AppendFlags
            };
            event(key(v, c)?, tracks(ids)?, playable_flags(flags, count)?)
        }
        (RESTORE, [cursor, repeat, shuffle, position_us, count, values @ ..]) => {
            let count = index(count)?;
            if count > MAX_TRACKS || values.len() < 2 * count || *shuffle > 1 {
                return None;
            }
            let (ids, tail) = values.split_at(count);
            let (order, flags) = tail.split_at(count);
            let playable = if flags.is_empty() {
                None
            } else {
                Some(playable_flags(flags, count)?)
            };
            Restore {
                tracks: tracks(ids)?,
                cursor: index(cursor)?,
                repeat: repeat_mode(*repeat)?,
                shuffled: *shuffle == 1,
                position_us: *position_us,
                visible_order: order.iter().map(index).collect::<Option<_>>()?,
                playable,
            }
        }
        _ => return None,
    })
}

// Only integers, booleans and fixed enum literals. No caller-supplied strings.
fn optional<T>(value: Option<T>, encode: impl FnOnce(T) -> String) -> String {
    value.map_or_else(|| "null".to_owned(), encode)
}

fn key_fields(k: QueueKey) -> String {
    format!(r#""version":{},"cursor":{}"#, k.version.0, k.cursor)
}

fn row_fields(r: Row) -> String {
    format!(
        r#""track_id":{},"occurrence":{}"#,
        r.track_id.0, r.occurrence
    )
}

fn binding_fields(b: Binding) -> String {
    format!(
        r#""request_id":{},"generation":{}"#,
        b.request_id.0, b.generation.0
    )
}

fn command_fields(c: Command) -> String {
    let (name, frame) = match c {
        Command::Next => ("next", None),
        Command::Previous => ("previous", None),
        Command::Stop => ("stop", None),
        Command::Pause => ("pause", None),
        Command::Resume => ("resume", None),
        Command::Seek(frame) => ("seek", Some(frame)),
    };
    format!(
        r#""command":"{name}","frame":{}"#,
        optional(frame, |n| n.to_string())
    )
}

fn work_json(w: Work, pending: Option<&Pending>) -> String {
    use Work::*;
    let (kind, fields) = match w {
        Fetch(o, r) => ("fetch", format!(r#""object":{},{}"#, o.0, row_fields(r))),
        Cancel(r, o) => (
            "cancel",
            format!(r#""request_id":{},"object":{}"#, r.0, o.0),
        ),
        CancelPrefetch(o) => ("cancel_prefetch", format!(r#""object":{}"#, o.0)),
        StopOutput(b) => ("stop_output", binding_fields(b)),
        Decode(r, o) => (
            "decode",
            format!(r#""request_id":{},"object":{}"#, r.0, o.0),
        ),
        Load(b) | LoadPaused(b) => {
            let kind = if matches!(w, Load(_)) {
                "load"
            } else {
                "load_paused"
            };
            let frame = pending
                .expect("load requires validated pending PCM")
                .start_frame;
            (
                kind,
                format!(r#"{},"start_frame":{frame}"#, binding_fields(b)),
            )
        }
        Control(old, new, cmd) => (
            "control",
            format!(
                r#"{},"previous_generation":{},{}"#,
                binding_fields(new),
                old.generation.0,
                command_fields(cmd)
            ),
        ),
    };
    format!(r#"{{"kind":"{kind}",{fields}}}"#)
}

fn output_json(o: Output) -> String {
    let pcm = optional(o.pcm, |p| {
        format!(
            r#"{{"sample_rate":{},"frames":{}}}"#,
            p.sample_rate, p.frames
        )
    });
    let phase = match o.phase {
        Phase::Loading => "loading",
        Phase::Loaded => "loaded",
        Phase::Playing => "playing",
        Phase::Paused => "paused",
        Phase::Stopping => "stopping",
        Phase::Controlling { .. } => "controlling",
    };
    let control = if let Phase::Controlling {
        command,
        was_paused,
    } = o.phase
    {
        format!(r#"{},"was_paused":{was_paused}"#, command_fields(command))
    } else {
        r#""command":null,"frame":null,"was_paused":null"#.to_owned()
    };
    format!(
        r#"{{{},"phase":"{phase}","completed_frames":{},"pcm":{pcm},{control}}}"#,
        binding_fields(o.binding),
        o.completed_frames
    )
}

fn snapshot_json(s: Snapshot) -> String {
    let queue = optional(s.queue, |q| {
        use std::fmt::Write;
        let mut json = format!(
            r#"{{{},"shuffled":{},"rows":["#,
            key_fields(q.key()),
            q.shuffled()
        );
        for (i, row) in q.rows().iter().enumerate() {
            if i > 0 {
                json.push(',');
            }
            write!(
                json,
                r#"{{"track_id":{},"occurrence":{}"#,
                row.track_id.0, row.occurrence
            )
            .unwrap();
            if !q.playable(row.track_id) {
                json.push_str(r#","playable":false"#);
            }
            json.push('}');
        }
        json.push_str(r#"],"visible_order":["#);
        for (i, original) in q.visible_order().enumerate() {
            if i > 0 {
                json.push(',');
            }
            write!(json, "{original}").unwrap();
        }
        json.push_str("]}");
        json
    });
    let repeat = match s.repeat {
        Repeat::Off => "off",
        Repeat::One => "one",
        Repeat::All => "all",
    };
    let pending = optional(s.pending, |p| {
        format!(
            r#"{{{},"request_id":{},"track_id":{},"occurrence":{},"stage":"{}","object":{},"autoplay":{},"position_us":{}}}"#,
            key_fields(p.queue_key()),
            p.request_id.0,
            p.track_id.0,
            p.occurrence,
            p.stage.as_str(),
            p.object.0,
            p.autoplay,
            p.position_us
        )
    });
    let prefetch = optional(s.prefetch, |p| {
        format!(
            r#"{{{},"object":{},"ready":{}}}"#,
            row_fields(p.row),
            p.object.0,
            p.ready
        )
    });
    let output = optional(s.output, output_json);
    let failure = |e: Failure| {
        let reason = match e.reason {
            Reason::Capacity => "capacity",
            Reason::NoLossless => "no_lossless",
            Reason::Source => "source",
            Reason::Download => "download",
            Reason::Decode => "decode",
            Reason::Output => "output",
            Reason::DeviceLost => "device_lost",
        };
        let rejected = optional(e.rejected_load, |k| format!("{{{}}}", key_fields(k)));
        format!(
            r#"{{{},"request_id":{},"reason":"{reason}","rejected_load":{rejected}}}"#,
            row_fields(e.row),
            e.request_id.0
        )
    };
    let error = optional(s.error, failure);
    let skip = s
        .last_skip
        .map_or_else(String::new, |e| format!(r#","last_skip":{}"#, failure(e)));
    format!(
        r#"{{"queue":{queue},"repeat":"{repeat}","pending":{pending},"prefetch":{prefetch},"output":{output},"error":{error}{skip}}}"#
    )
}

fn transition_json(t: Transition) -> String {
    let outcome = match t.outcome {
        Outcome::Applied => "applied",
        Outcome::Ignored => "ignored",
        Outcome::Conflict => "conflict",
    };
    let work = t
        .work
        .into_iter()
        .map(|w| work_json(w, t.snapshot.pending.as_ref()))
        .collect::<Vec<_>>()
        .join(",");
    format!(
        r#"{{"version":{},"outcome":"{outcome}","http_status":{},"snapshot":{},"work":[{work}]}}"#,
        t.version,
        t.outcome.http_status(),
        snapshot_json(t.snapshot)
    )
}
