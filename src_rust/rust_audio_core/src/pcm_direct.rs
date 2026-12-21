use super::{
    alsa_ffi::*, configure_mmap_thread_realtime, frames_for_duration_us, push_thread_event,
    update_mmap_thread_diagnostics, AlsaMmapCtx, MmapBufferSize, MmapThreadDiagnosticsHandle,
    ThreadEventQueue, EVT_EOS, EVT_ERROR,
};
use std::collections::BTreeMap;
use std::fs::File;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::ptr::{self, NonNull};
use std::sync::{
    atomic::{AtomicBool, AtomicU64, Ordering},
    mpsc::{self, Receiver, SyncSender},
    Arc, Mutex,
};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

const FRAME_BYTES: usize = 8;
const STARTUP_WINDOW_BYTES: usize = 64 * 1024;

const SOURCE_COMPLETE: u32 = 1;
const SOURCE_UNCERTAIN: u32 = 2;
const SOURCE_QUIESCED: u32 = 4;
const SOURCE_BIND: libc::Ioctl = libc::_IOW::<SourceBind>(b'A' as u32, 0xfc);
const SOURCE_STATUS: libc::Ioctl = libc::_IOR::<SourceStatus>(b'A' as u32, 0xfd);
const SOURCE_QUIESCE: libc::Ioctl = libc::_IO(b'A' as u32, 0xfe);
const SOURCE_NOTIFY: libc::Ioctl = libc::_IOW::<i32>(b'A' as u32, 0xff);
const SOURCE_QUIESCE_TIMEOUT: Duration = Duration::from_millis(100);
const SOURCE_QUIESCE_POLL: Duration = Duration::from_millis(1);
const SOURCE_STATUS_DEMAND_TIMEOUT: Duration = Duration::from_millis(20);
const SOURCE_PAGES: &str = "source-pages";

#[repr(C)]
struct SourceBind {
    flags: u32,
    source_fd: i32,
    offset_bytes: u64,
    length_bytes: u64,
}

#[repr(C)]
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
struct SourceStatus {
    submitted_bytes: u64,
    completed_prefix_bytes: u64,
    error: i32,
    flags: u32,
}

impl SourceStatus {
    fn read(fd: RawFd) -> Result<Self, i32> {
        let mut status = Self::default();
        let rc = unsafe { libc::ioctl(fd, SOURCE_STATUS, &mut status) };
        if rc < 0 {
            return Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO));
        }
        Ok(status)
    }

    fn validate(self, length: u64, frame_bytes: u64) -> Result<Self, &'static str> {
        if self.flags & SOURCE_UNCERTAIN != 0 {
            return Err("completion_uncertain");
        }
        if self.flags & !(SOURCE_COMPLETE | SOURCE_QUIESCED) != 0
            || self.completed_prefix_bytes > self.submitted_bytes
            || self.submitted_bytes > length
            || self.completed_prefix_bytes % frame_bytes != 0
            || self.submitted_bytes % frame_bytes != 0
            || (self.flags & SOURCE_COMPLETE != 0
                && (self.completed_prefix_bytes != length || self.error != 0))
            || (self.flags & SOURCE_QUIESCED != 0 && !self.exact_prefix())
        {
            return Err("invalid_completion");
        }
        Ok(self)
    }

    fn no_submission(self) -> bool {
        self.submitted_bytes == 0 && self.completed_prefix_bytes == 0 && self.flags == 0
    }

    fn exact_prefix(self) -> bool {
        self.error == 0 && self.completed_prefix_bytes == self.submitted_bytes
    }
}

fn drain_eventfd(fd: RawFd) -> Result<bool, i32> {
    let mut value = 0_u64;
    loop {
        let rc = unsafe { libc::read(fd, (&mut value as *mut u64).cast(), size_of::<u64>()) };
        if rc == size_of::<u64>() as isize {
            return Ok(true);
        }
        if rc >= 0 {
            return Err(libc::EIO);
        }
        match io::Error::last_os_error().raw_os_error() {
            Some(libc::EINTR) => continue,
            Some(libc::EAGAIN) => return Ok(false),
            error => return Err(error.unwrap_or(libc::EIO)),
        }
    }
}

#[derive(Debug, Eq, PartialEq)]
enum SourceWake {
    Command,
    PcmFault,
    Status,
    NotificationLost,
}

struct SourceNotification {
    event: OwnedFd,
    binding: u64,
    initial_status: bool,
}

impl SourceNotification {
    fn new(event: OwnedFd, binding: u64) -> Self {
        Self { event, binding, initial_status: true }
    }

    fn register(pcm_fd: RawFd, binding: u64) -> Option<Self> {
        let fd = unsafe { libc::eventfd(0, libc::EFD_CLOEXEC | libc::EFD_NONBLOCK) };
        if fd < 0 {
            return None;
        }
        let event = unsafe { OwnedFd::from_raw_fd(fd) };
        if unsafe { libc::ioctl(pcm_fd, SOURCE_NOTIFY, &fd) } < 0 {
            return None;
        }
        Some(Self::new(event, binding))
    }

    fn timeout_ms(&self) -> libc::c_int {
        if self.initial_status { 0 } else { -1 }
    }

    fn wait(&mut self, command_fd: RawFd, pcm_fd: RawFd) -> Result<SourceWake, i32> {
        let mut fds = [
            libc::pollfd { fd: command_fd, events: libc::POLLIN, revents: 0 },
            libc::pollfd { fd: self.event.as_raw_fd(), events: libc::POLLIN, revents: 0 },
            // ALSA can enter XRUN or SUSPENDED after the source's final hint.
            // Observe only durable error flags, without subscribing to writes.
            libc::pollfd { fd: pcm_fd, events: 0, revents: 0 },
        ];
        let rc = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, self.timeout_ms()) };
        if rc < 0 {
            return Err(io::Error::last_os_error().raw_os_error().unwrap_or(libc::EIO));
        }
        if fds[0].revents & libc::POLLIN != 0 {
            return Ok(SourceWake::Command);
        }
        let bad = libc::POLLERR | libc::POLLHUP | libc::POLLNVAL;
        if fds[0].revents & bad != 0 {
            return Err(libc::EIO);
        }
        if fds[2].revents & bad != 0 {
            return Ok(SourceWake::PcmFault);
        }
        self.initial_status = false;
        // Read readiness before STATUS. Any transition after this read
        // remains readable for the next wait, even if STATUS has caught it.
        if fds[1].revents & bad != 0
            || (fds[1].revents & libc::POLLIN != 0 && drain_eventfd(self.event.as_raw_fd()).is_err())
        {
            return Ok(SourceWake::NotificationLost);
        }
        Ok(SourceWake::Status)
    }
}

#[derive(Clone, Copy)]
struct SourceRun {
    pcm_fd: RawFd,
    from_frame: u64,
    frame_bytes: u64,
    length_bytes: u64,
}

impl SourceRun {
    fn binding(self, source_fd: RawFd) -> SourceBind {
        SourceBind {
            flags: 0,
            source_fd,
            offset_bytes: self.from_frame * self.frame_bytes,
            length_bytes: self.length_bytes,
        }
    }

    fn status(self) -> Result<SourceStatus, &'static str> {
        SourceStatus::read(self.pcm_fd)
            .map_err(|_| "status_failed")?
            .validate(self.length_bytes, self.frame_bytes)
    }

    fn quiesce(self) -> Result<(), i32> {
        if unsafe { libc::ioctl(self.pcm_fd, SOURCE_QUIESCE) } < 0 {
            return Err(io::Error::last_os_error()
                .raw_os_error()
                .unwrap_or(libc::EIO));
        }
        Ok(())
    }

    fn wait_for_quiesced(
        self,
        read_status: &mut impl FnMut() -> Result<SourceStatus, i32>,
        timeout: Duration,
    ) -> Result<SourceStatus, &'static str> {
        let deadline = Instant::now() + timeout;
        let mut previous: Option<SourceStatus> = None;
        while Instant::now() < deadline {
            match read_status() {
                Ok(status) => {
                    let status = status.validate(self.length_bytes, self.frame_bytes)?;
                    if status.error != 0 {
                        return Err("device_completion_error");
                    }
                    if previous.is_some_and(|last| {
                        status.submitted_bytes < last.submitted_bytes
                            || status.completed_prefix_bytes < last.completed_prefix_bytes
                    }) {
                        return Err("quiesce_counter_regressed");
                    }
                    if status.flags & SOURCE_QUIESCED != 0 {
                        return (Instant::now() < deadline)
                            .then_some(status)
                            .ok_or("quiesce_timeout");
                    }
                    previous = Some(status);
                }
                Err(libc::EAGAIN | libc::EINTR) => {}
                Err(_) => return Err("quiesce_status_failed"),
            }
            let remaining = deadline.saturating_duration_since(Instant::now());
            thread::sleep(SOURCE_QUIESCE_POLL.min(remaining));
        }
        Err("quiesce_timeout")
    }

    fn pause_receipt(
        self,
        gate: Result<(), i32>,
        mut read_status: impl FnMut() -> Result<SourceStatus, i32>,
        drop_pcm: impl FnOnce() -> bool,
        timeout: Duration,
    ) -> Result<SourceStatus, &'static str> {
        let before_drop = match gate {
            Ok(()) => self.wait_for_quiesced(&mut read_status, timeout).map(Some),
            Err(libc::ENOTTY | libc::ENOSYS | libc::EOPNOTSUPP) => Ok(None),
            Err(_) => Err("quiesce_ioctl_failed"),
        };
        // Cancel even after a timeout or error, without retrying playback.
        if !drop_pcm() {
            return Err("drop_failed");
        }
        let before_drop = before_drop?;
        // The bound owner persists across DROP, until PREPARE or CLOSE.
        let terminal = read_status()
            .map_err(|_| "terminal_status_failed")?
            .validate(self.length_bytes, self.frame_bytes)?;
        if !terminal.exact_prefix() {
            return Err("terminal_prefix_incomplete");
        }
        if let Some(receipt) = before_drop {
            if receipt != terminal {
                return Err("terminal_receipt_changed");
            }
        } else if terminal.flags & SOURCE_QUIESCED != 0 {
            return Err("unexpected_quiesced_receipt");
        }
        Ok(terminal)
    }
}

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(super) enum PreparedOutputConfig {
    #[default]
    SourcePages,
}

impl PreparedOutputConfig {
    // Retain both timing slots for the ABI. Device geometry is independent.
    pub(super) fn from_abi(mode: i32, _buffer_us: i32, _period_us: i32) -> Option<Self> {
        (mode == 0).then_some(Self::SourcePages)
    }

    fn requested(self) -> &'static str {
        SOURCE_PAGES
    }

    fn error(self, rejection: OutputRejection) -> String {
        format!("{}:{}", self.requested(), rejection.reason)
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
struct OutputRejection {
    phase: &'static str,
    reason: &'static str,
}

impl OutputRejection {
    fn prepare(reason: &'static str) -> Self {
        Self { phase: "prepare", reason }
    }
}

enum SourceStartFailure {
    Rejected(OutputRejection),
    Uncertain,
}

#[derive(Debug, Clone, Copy)]
pub(super) struct PreparedOutputStatus {
    generation: u64,
    requested: &'static str,
    actual: Option<&'static str>,
    rejection: Option<OutputRejection>,
    completed_frames: u64,
    completion_known: bool,
    wire_depth: i32,
}

impl PreparedOutputStatus {
    pub(super) fn json(self) -> String {
        // Route and reason values are static identifiers.
        let quoted = |field: Option<&'static str>| match field {
            Some(value) => format!("\"{value}\""),
            None => "null".into(),
        };
        let rejection = self.rejection.map_or_else(String::new, |failure| {
            format!(r#", "rejection":{{"phase":"{}","reason":"{}"}}"#, failure.phase, failure.reason)
        });
        format!(
            "{{\"generation\":{},\"requested\":\"{}\",\"actual\":{},\"fallback_reason\":null,\"completed_frames\":{},\"completion_known\":{}{rejection}}}",
            self.generation,
            self.requested,
            quoted(self.actual),
            self.completed_frames,
            self.completion_known,
        )
    }
}

#[derive(Clone, Copy)]
struct FamilyPeriods {
    period_48_us: u32,
}

impl FamilyPeriods {
    fn from_environment() -> Option<Self> {
        let period_441 = std::env::var("SROVA_PREPARED_PCM_PERIOD_441_US");
        let period_48 = std::env::var("SROVA_PREPARED_PCM_PERIOD_48_US");
        let profile = Self::from_values(period_441.as_deref().ok(), period_48.as_deref().ok());
        if profile.is_none()
            && (!matches!(period_441, Err(std::env::VarError::NotPresent))
                || !matches!(period_48, Err(std::env::VarError::NotPresent)))
        {
            eprintln!(
                "[alsa-mmap-pcm] family periods require SROVA_PREPARED_PCM_PERIOD_441_US=1610 and SROVA_PREPARED_PCM_PERIOD_48_US=1500 or 1750"
            );
        }
        profile
    }

    fn from_values(period_441: Option<&str>, period_48: Option<&str>) -> Option<Self> {
        if period_441 != Some("1610") {
            return None;
        }
        let period_48_us = match period_48 {
            Some("1500") => 1500,
            Some("1750") => 1750,
            _ => return None,
        };
        Some(Self { period_48_us })
    }

    fn period_frames(self, rate: u32) -> Option<u32> {
        let period_us = match rate {
            44_100 | 88_200 | 176_400 => 1610,
            48_000 | 96_000 | 192_000 => self.period_48_us,
            _ => return None,
        };
        let frame_micros = u64::from(period_us) * u64::from(rate);
        Some(((frame_micros + 500_000) / 1_000_000) as u32)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct FrameProfile {
    period_frames: u32,
    count: u32,
}

impl FrameProfile {
    fn parse(value: &str) -> Option<Self> {
        let (period, count) = value.split_once('x')?;
        let period_frames: u32 = period.trim().parse().ok()?;
        let count: u32 = count.trim().parse().ok()?;
        period_frames.checked_mul(count)?;
        if period_frames == 0 || count < 2 {
            return None;
        }
        Some(Self {
            period_frames,
            count,
        })
    }

    fn buffer_frames(self) -> u32 {
        self.period_frames * self.count
    }
}

fn parse_rate_overrides<T>(
    value: &str,
    parse: impl Fn(&str) -> Option<T>,
) -> Result<BTreeMap<u32, T>, String> {
    let mut profiles = BTreeMap::new();
    for row in value.split(',') {
        let (rate, value) = row
            .split_once(':')
            .ok_or_else(|| format!("invalid row {row:?}"))?;
        let rate = rate
            .trim()
            .parse::<u32>()
            .ok()
            .filter(|rate| (1..=i32::MAX as u32).contains(rate))
            .ok_or_else(|| format!("invalid output rate in row {row:?}"))?;
        let profile = parse(value.trim()).ok_or_else(|| format!("invalid value in row {row:?}"))?;
        if profiles.insert(rate, profile).is_some() {
            return Err(format!("duplicate output rate {rate}"));
        }
    }
    Ok(profiles)
}

fn read_rate_overrides<T>(
    name: &str,
    parse: impl Fn(&str) -> Option<T>,
) -> BTreeMap<u32, T> {
    let result = match std::env::var(name) {
        Ok(value) => parse_rate_overrides(&value, parse),
        Err(std::env::VarError::NotPresent) => return BTreeMap::new(),
        Err(err) => Err(err.to_string()),
    };
    result.unwrap_or_else(|err| {
        eprintln!("[alsa-mmap-pcm] ignoring {name}: {err}");
        BTreeMap::new()
    })
}

#[derive(Default)]
struct PreparedProfiles {
    family_periods: Option<FamilyPeriods>,
    frame_profiles: BTreeMap<u32, FrameProfile>,
}

impl PreparedProfiles {
    fn from_environment() -> Self {
        Self {
            family_periods: FamilyPeriods::from_environment(),
            frame_profiles: read_rate_overrides(
                "SROVA_PREPARED_PCM_FRAME_PROFILES",
                FrameProfile::parse,
            ),
        }
    }
}

#[derive(Clone, Copy)]
pub(super) enum SampleFormat {
    S16Le,
    S24Le,
    S32Le,
}

impl SampleFormat {
    pub(super) fn from_code(code: u32) -> Result<Self, String> {
        match code {
            16 => Ok(Self::S16Le),
            24 => Ok(Self::S24Le),
            32 => Ok(Self::S32Le),
            _ => Err(format!("unsupported prepared PCM format {code}")),
        }
    }

    fn frame_bytes(self) -> usize {
        match self {
            Self::S16Le => 4,
            Self::S24Le => 6,
            Self::S32Le => FRAME_BYTES,
        }
    }
}

pub(super) struct PreparedPcm {
    file: File,
    data: NonNull<u8>,
    size: usize,
    format: SampleFormat,
    pub(super) rate: u32,
    frames: u64,
    pub(super) generation: u64,
    startup_lock_error: Option<i32>,
}

// Seals prevent mutation and truncation. Ownership of the mapping moves to
// the one writer, then back to the control caller for deallocation.
unsafe impl Send for PreparedPcm {}

fn pcm_bytes(frames: u64, frame_bytes: usize) -> Result<usize, String> {
    let max_frames = isize::MAX as u64 / frame_bytes as u64;
    if frames == 0 || frames > max_frames {
        return Err("invalid prepared PCM frame count".into());
    }
    Ok(frames as usize * frame_bytes)
}

impl PreparedPcm {
    pub(super) fn new_with_format(
        fd: RawFd,
        rate: u32,
        channels: u32,
        frames: u64,
        generation: u64,
        format: SampleFormat,
    ) -> Result<Self, String> {
        let size = pcm_bytes(frames, format.frame_bytes())?;
        if channels != 2 || rate == 0 || rate > i32::MAX as u32 {
            return Err("prepared PCM requires stereo and a valid rate".into());
        }
        let duplicate = unsafe { libc::fcntl(fd, libc::F_DUPFD_CLOEXEC, 0) };
        if duplicate < 0 {
            return Err(format!("duplicate PCM fd: {}", io::Error::last_os_error()));
        }
        let file = unsafe { File::from_raw_fd(duplicate) };
        let need_seals = libc::F_SEAL_WRITE | libc::F_SEAL_SHRINK | libc::F_SEAL_GROW;
        let seals = unsafe { libc::fcntl(file.as_raw_fd(), libc::F_GET_SEALS) };
        if seals < 0 || seals & need_seals != need_seals {
            return Err("prepared PCM fd is not sealed".into());
        }
        let size_on_disk = file
            .metadata()
            .map_err(|e| format!("stat PCM fd: {e}"))?
            .len();
        if size_on_disk != size as u64 {
            return Err("prepared PCM fd does not equal the declared byte length".into());
        }
        let mapped = unsafe {
            libc::mmap(
                ptr::null_mut(),
                size,
                libc::PROT_READ,
                // A duplicate retains the producer's O_RDWR mode. A
                // read-only private mapping can share the immutable file
                // pages without requesting a potentially writable VMA.
                libc::MAP_PRIVATE | libc::MAP_POPULATE,
                file.as_raw_fd(),
                0,
            )
        };
        if mapped == libc::MAP_FAILED {
            return Err(format!("mmap prepared PCM: {}", io::Error::last_os_error()));
        }
        let data = NonNull::new(mapped.cast()).ok_or("null prepared PCM mapping")?;
        let startup_lock_error =
            if unsafe { libc::mlock(mapped, size.min(STARTUP_WINDOW_BYTES)) } == 0 {
                None
            } else {
                Some(
                    io::Error::last_os_error()
                        .raw_os_error()
                        .unwrap_or(libc::EIO),
                )
            };
        Ok(Self {
            file,
            data,
            size,
            format,
            rate,
            frames,
            generation,
            startup_lock_error,
        })
    }

    #[cfg(test)]
    fn span(&self, frame: u64, frames: usize) -> &[u8] {
        let frame_bytes = self.format.frame_bytes();
        let start = frame as usize * frame_bytes;
        let bytes = frames * frame_bytes;
        debug_assert!(start + bytes <= self.size);
        unsafe { std::slice::from_raw_parts(self.data.as_ptr().add(start), bytes) }
    }
}

impl Drop for PreparedPcm {
    fn drop(&mut self) {
        unsafe { libc::munmap(self.data.as_ptr().cast(), self.size) };
    }
}

enum Command {
    Load(PreparedPcm, PreparedOutputConfig),
    Play,
    Pause,
    Seek(u64),
    SampleSourceProgress(u64),
    Stop,
    Shutdown,
}

#[derive(Clone, Copy, Eq, PartialEq)]
enum HaltMode {
    Pause,
    Reprepare,
    Close,
}

type Reply = (Result<(), String>, Option<PreparedPcm>);
type Request = (Command, SyncSender<Reply>);

pub(super) struct OutputConfig {
    pub(super) device: String,
    pub(super) buffer_us: i32,
    pub(super) period_us: i32,
    pub(super) priority: i32,
}

impl OutputConfig {
    fn frame_request(&self, rate: u32, family: Option<FamilyPeriods>) -> (u32, MmapBufferSize) {
        if let Some(period) = family.and_then(|profile| profile.period_frames(rate)) {
            return (period, MmapBufferSize::FourPeriods);
        }
        let period = frames_for_duration_us(self.period_us, rate, 1, 4096);
        let buffer = frames_for_duration_us(self.buffer_us, rate, period * 2, 16_384);
        (period as u32, MmapBufferSize::Near(buffer as u32))
    }
}

#[derive(Debug, Default)]
struct Progress {
    playing: AtomicBool,
    position: AtomicU64,
    submitted: AtomicU64,
    xruns: AtomicU64,
    source_notification: AtomicU64,
    pending_source_sample: AtomicU64,
}

impl Progress {
    fn claim_source_sample(&self) -> Option<u64> {
        let binding = self.source_notification.load(Ordering::Acquire);
        if binding == 0
            || self.pending_source_sample.compare_exchange(0, binding, Ordering::AcqRel, Ordering::Relaxed).is_err()
        {
            return None;
        }
        if self.source_notification.load(Ordering::Acquire) == binding {
            Some(binding)
        } else {
            self.finish_source_sample(binding);
            None
        }
    }

    fn finish_source_sample(&self, binding: u64) {
        let _ = self.pending_source_sample.compare_exchange(binding, 0, Ordering::Release, Ordering::Relaxed);
    }
}

#[derive(Debug)]
pub(super) struct DirectOutput {
    wake: Arc<OwnedFd>,
    tx: mpsc::Sender<Request>,
    thread: Option<JoinHandle<()>>,
    progress: Arc<Progress>,
    pub(super) diagnostics: MmapThreadDiagnosticsHandle,
    pub(super) events: ThreadEventQueue,
    output_status: Arc<Mutex<Option<PreparedOutputStatus>>>,
    pub(super) generation: u64,
    pub(super) rate: u32,
    frames: u64,
}

impl DirectOutput {
    pub(super) fn new(config: OutputConfig) -> Result<Self, String> {
        Self::new_with_profiles(config, PreparedProfiles::from_environment())
    }

    fn new_with_profiles(config: OutputConfig, profiles: PreparedProfiles) -> Result<Self, String> {
        let fd = unsafe { libc::eventfd(0, libc::EFD_CLOEXEC | libc::EFD_NONBLOCK) };
        if fd < 0 {
            return Err(format!(
                "prepared PCM eventfd: {}",
                io::Error::last_os_error()
            ));
        }
        let wake = Arc::new(unsafe { OwnedFd::from_raw_fd(fd) });
        let (tx, rx) = mpsc::channel();
        let progress = Arc::new(Progress::default());
        let diagnostics = MmapThreadDiagnosticsHandle::default();
        let events = ThreadEventQueue::default();
        let output_status = Arc::new(Mutex::new(None));
        let worker = Writer {
            config,
            profiles,
            prepared_config: PreparedOutputConfig::default(),
            wake: wake.clone(),
            progress: progress.clone(),
            diagnostics: diagnostics.clone(),
            events: events.clone(),
            source: None,
            ctx: None,
            output_status: output_status.clone(),
            source_run: None,
            source_notification: None,
            source_binding: 0,
            resume_blocked: false,
            fds: Vec::new(),
            cursor: 0,
            played: 0,
            fallback_delay: false,
        };
        const WRITER_CPU: &str = "SROVA_PREPARED_PCM_CPU";
        let cpu = match std::env::var(WRITER_CPU) {
            Ok(value) => Some(
                value
                    .parse::<usize>()
                    .ok()
                    .filter(|&cpu| cpu < libc::CPU_SETSIZE as usize)
                    .ok_or_else(|| format!("invalid {WRITER_CPU} CPU number"))?,
            ),
            Err(std::env::VarError::NotPresent) => None,
            Err(err) => return Err(format!("read {WRITER_CPU}: {err}")),
        };
        let thread = thread::Builder::new()
            .name("alsa-mmap-pcm".into())
            .spawn(move || {
                if let Some(cpu) = cpu {
                    let pinned = unsafe {
                        let mut mask: libc::cpu_set_t = std::mem::zeroed();
                        libc::CPU_SET(cpu, &mut mask);
                        libc::sched_setaffinity(0, std::mem::size_of_val(&mask), &mask)
                    };
                    if pinned != 0 {
                        eprintln!(
                            "[alsa-mmap-pcm] cannot pin writer to CPU{cpu}: {}",
                            io::Error::last_os_error()
                        );
                        return;
                    }
                }
                worker.run(rx);
            })
            .map_err(|e| format!("start prepared PCM writer: {e}"))?;
        Ok(Self {
            wake,
            tx,
            thread: Some(thread),
            progress,
            diagnostics,
            events,
            output_status,
            generation: 0,
            rate: 0,
            frames: 0,
        })
    }

    fn send_command(&self, command: Command) -> Result<Receiver<Reply>, String> {
        let (ack, result) = mpsc::sync_channel(1);
        self.tx
            .send((command, ack))
            .map_err(|_| "prepared PCM writer has stopped")?;
        let one = 1u64.to_ne_bytes();
        loop {
            let rc = unsafe { libc::write(self.wake.as_raw_fd(), one.as_ptr().cast(), one.len()) };
            if rc == one.len() as isize {
                break;
            }
            match io::Error::last_os_error().raw_os_error() {
                Some(libc::EINTR) => continue,
                Some(libc::EAGAIN) => break, // eventfd already readable
                _ => return Err("unable to notify prepared PCM writer".into()),
            }
        }
        Ok(result)
    }

    fn request(&self, command: Command) -> Result<(), String> {
        // The mapping returned alongside the result drops on the control thread.
        self.send_command(command)?
            .recv()
            .map_err(|_| "prepared PCM writer disconnected")?
            .0
    }

    pub(super) fn load(&mut self, source: PreparedPcm, config: PreparedOutputConfig) -> Result<(), String> {
        let (rate, generation, frames) = (source.rate, source.generation, source.frames);
        self.request(Command::Load(source, config))?;
        self.rate = rate;
        self.generation = generation;
        self.frames = frames;
        Ok(())
    }

    pub(super) fn play(&self) -> Result<(), String> {
        self.request(Command::Play)
    }

    pub(super) fn pause(&self) -> Result<(), String> {
        self.request(Command::Pause)
    }

    pub(super) fn stop(&self) -> Result<(), String> {
        self.request(Command::Stop)
    }

    pub(super) fn seek(&self, seconds: f64) -> Result<(), String> {
        self.request(Command::Seek(
            ((seconds * self.rate as f64) as u64).min(self.frames),
        ))
    }

    pub(super) fn position(&self) -> f64 {
        self.progress.position.load(Ordering::Relaxed) as f64 / self.rate.max(1) as f64
    }

    pub(super) fn sample_source_progress(&self) {
        let Some(binding) = self.progress.claim_source_sample() else {
            return;
        };
        match self.send_command(Command::SampleSourceProgress(binding)) {
            Ok(reply) => {
                // On timeout, leave the slot to the writer. Duplicate
                // observations can use the last proof without queuing more work.
                let _ = reply.recv_timeout(SOURCE_STATUS_DEMAND_TIMEOUT);
            }
            Err(_) => self.progress.finish_source_sample(binding),
        }
    }

    pub(super) fn duration(&self) -> f64 {
        self.frames as f64 / self.rate.max(1) as f64
    }

    pub(super) fn is_playing(&self) -> bool {
        self.progress.playing.load(Ordering::Relaxed)
    }

    pub(super) fn output_status(&self) -> Option<PreparedOutputStatus> {
        *self.output_status.lock().ok()?
    }

    pub(super) fn wire_depth(&self) -> i32 {
        self.output_status().map_or(32, |status| status.wire_depth)
    }

    pub(super) fn diagnostic_fields(&self) -> (u64, u64, u64) {
        (
            self.progress.position.load(Ordering::Relaxed),
            self.progress.submitted.load(Ordering::Relaxed),
            self.progress.xruns.load(Ordering::Relaxed),
        )
    }
}

impl Drop for DirectOutput {
    fn drop(&mut self) {
        let _ = self.request(Command::Shutdown);
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

struct Writer {
    config: OutputConfig,
    profiles: PreparedProfiles,
    prepared_config: PreparedOutputConfig,
    wake: Arc<OwnedFd>,
    progress: Arc<Progress>,
    diagnostics: MmapThreadDiagnosticsHandle,
    events: ThreadEventQueue,
    source: Option<PreparedPcm>,
    ctx: Option<AlsaMmapCtx>,
    output_status: Arc<Mutex<Option<PreparedOutputStatus>>>,
    source_run: Option<SourceRun>,
    source_notification: Option<SourceNotification>,
    source_binding: u64,
    resume_blocked: bool,
    fds: Vec<libc::pollfd>,
    cursor: u64,
    played: u64,
    fallback_delay: bool,
}

impl Writer {
    fn publish_position(&self) {
        self.progress.position.store(self.played, Ordering::Relaxed);
        self.progress
            .submitted
            .store(self.cursor, Ordering::Relaxed);
    }

    fn close_pcm(&mut self) {
        self.clear_source_notification();
        self.ctx = None;
        self.fds.truncate(1);
    }

    fn clear_source_notification(&mut self) {
        let retired = self.progress.source_notification.swap(0, Ordering::AcqRel);
        if retired != 0 {
            self.progress.finish_source_sample(retired);
        }
        self.source_notification = None;
    }

    fn open_pcm(
        &self,
        rate: u32,
        period: u32,
        buffer: MmapBufferSize,
        format: SampleFormat,
    ) -> Result<AlsaMmapCtx, String> {
        let (alsa_format, frame_bytes, label) = match format {
            SampleFormat::S16Le => (SND_PCM_FORMAT_S16_LE, 4, "S16_LE"),
            SampleFormat::S32Le => (SND_PCM_FORMAT_S32_LE, FRAME_BYTES, "S32_LE"),
            SampleFormat::S24Le => {
                return Err("packed S24 is unavailable for source-page output".into());
            }
        };
        AlsaMmapCtx::open(
            &self.config.device,
            rate,
            period,
            buffer,
            alsa_format,
            frame_bytes,
            label,
            SND_PCM_NONBLOCK,
        )
    }

    fn open_for_rate(&self, rate: u32, format: SampleFormat) -> Result<AlsaMmapCtx, String> {
        let frame_profile = self.profiles.frame_profiles.get(&rate);
        if let Some(profile) = frame_profile {
            let period = profile.period_frames;
            let count = profile.count;
            let buffer = profile.buffer_frames();
            eprintln!(
                "[alsa-mmap-pcm] exact geometry requested rate={rate} period={period} count={count} buffer={buffer}"
            );
            match self.open_pcm(rate, period, MmapBufferSize::ExactPeriods(count), format) {
                Ok(ctx) => return Ok(ctx),
                Err(err) => eprintln!("[alsa-mmap-pcm] exact geometry rejected: {err}"),
            }
        }

        let (period, buffer) = self.config.frame_request(rate, self.profiles.family_periods);
        if frame_profile.is_some() {
            let (mode, requested_buffer) = match buffer {
                MmapBufferSize::Near(frames) => ("legacy-us", frames),
                _ => ("family-us", period * super::PREPARED_PCM_PERIOD_COUNT),
            };
            eprintln!(
                "[alsa-mmap-pcm] fallback={mode} requested rate={rate} period={period} buffer={requested_buffer}"
            );
        }
        self.open_pcm(rate, period, buffer, format)
    }

    fn prepare_format(&mut self, rate: u32, format: SampleFormat) -> Result<(), String> {
        if let Some(ctx) = self.ctx.as_mut()
            .filter(|ctx| ctx.rate == rate && ctx.frame_bytes == format.frame_bytes())
        {
            let rc = unsafe { snd_pcm_prepare(ctx.pcm.0) };
            if rc >= 0 {
                ctx.reset_start_sequence();
                return Ok(());
            }
        }
        self.close_pcm();
        let ctx = self.open_for_rate(rate, format)?;
        if ctx.rate != rate {
            return Err(format!(
                "prepared PCM needs {rate} Hz; ALSA chose {} Hz",
                ctx.rate
            ));
        }
        let count = unsafe { snd_pcm_poll_descriptors_count(ctx.pcm.0) };
        if count < 1 {
            return Err(format!(
                "prepared PCM has no ALSA poll descriptors rc={count}"
            ));
        }
        self.fds.resize(
            count as usize + 1,
            libc::pollfd {
                fd: -1,
                events: 0,
                revents: 0,
            },
        );
        let fds = &mut self.fds[1..];
        let rc = unsafe { snd_pcm_poll_descriptors(ctx.pcm.0, fds.as_mut_ptr(), count as u32) };
        if rc != count {
            self.fds.truncate(1);
            return Err(format!("prepared PCM ALSA poll descriptor setup rc={rc}"));
        }
        update_mmap_thread_diagnostics(&self.diagnostics, |diag| {
            diag.negotiated_rate = ctx.rate;
            diag.period_frames = ctx.period_frames;
            diag.buffer_frames = ctx.buffer_frames;
        });
        eprintln!(
            "[alsa-mmap-pcm] opened {} format={} rate={} period={} buffer={} frames",
            self.config.device, ctx.format_label, ctx.rate, ctx.period_frames, ctx.buffer_frames
        );
        self.ctx = Some(ctx);
        Ok(())
    }

    fn selected_pcm_fd(&self) -> Result<RawFd, &'static str> {
        let ctx = self.ctx.as_ref().ok_or("unsupported_output")?;
        // Only a direct ALSA hardware handle publishes its owned kernel PCM fd
        // here. Never send the sound-specific request to a plugin descriptor.
        let [_, hardware] = self.fds.as_slice() else {
            return Err("unsupported_output");
        };
        if unsafe { snd_pcm_type(ctx.pcm.0) } != SND_PCM_TYPE_HW {
            return Err("unsupported_output");
        }
        let mut metadata = std::mem::MaybeUninit::<libc::stat>::uninit();
        if unsafe { libc::fstat(hardware.fd, metadata.as_mut_ptr()) } != 0
            || unsafe { metadata.assume_init() }.st_mode & libc::S_IFMT != libc::S_IFCHR
        {
            return Err("unsupported_output");
        }
        Ok(hardware.fd)
    }

    fn source_capability(&self) -> Result<RawFd, &'static str> {
        let fd = self.selected_pcm_fd()?;
        match SourceStatus::read(fd) {
            Err(libc::ENODATA) => Ok(fd),
            Err(libc::ENOTTY | libc::ENOSYS) => Err("unsupported_kernel"),
            Err(libc::EOPNOTSUPP) => Err("unsupported_endpoint"),
            Err(libc::EACCES | libc::EPERM) => Err("source_permission"),
            _ => Err("source_probe_failed"),
        }
    }

    fn prepare_route(&mut self, source: &PreparedPcm) -> Result<(), OutputRejection> {
        if matches!(source.format, SampleFormat::S24Le) {
            return Err(OutputRejection::prepare("unsupported_source_format"));
        }
        self.prepare_format(source.rate, source.format)
            .map_err(|_| OutputRejection::prepare("source_format_unavailable"))?;
        self.source_capability().map(|_| ()).map_err(OutputRejection::prepare)
    }

    fn update_output_status(&self, change: impl FnOnce(&mut PreparedOutputStatus)) {
        if let Ok(mut snapshot) = self.output_status.lock() {
            if let Some(status) = snapshot.as_mut() {
                change(status);
            }
        }
    }

    fn start_source_pages(
        &mut self,
        rate: u32,
        format: SampleFormat,
        frames: u64,
    ) -> Result<(), SourceStartFailure> {
        use SourceStartFailure::{Rejected, Uncertain};

        if self.ctx.is_none() {
            self.prepare_format(rate, format)
                .map_err(|_| Rejected(OutputRejection::prepare("source_open_failed")))?;
        }
        let fd = self.source_capability().map_err(|reason| Rejected(OutputRejection::prepare(reason)))?;
        let frame_bytes = format.frame_bytes() as u64;
        let run = SourceRun {
            pcm_fd: fd,
            from_frame: self.cursor,
            frame_bytes,
            length_bytes: (frames - self.cursor) * frame_bytes,
        };
        let bind = run.binding(self.source.as_ref().unwrap().file.as_raw_fd());
        if unsafe { libc::ioctl(fd, SOURCE_BIND, &bind) } < 0 {
            let reason = match io::Error::last_os_error().raw_os_error() {
                Some(libc::ENOTTY | libc::ENOSYS) => "unsupported_kernel",
                Some(libc::EOPNOTSUPP) => "unsupported_endpoint",
                Some(libc::EACCES | libc::EPERM) => "source_permission",
                _ => "source_bind_failed",
            };
            return Err(Rejected(OutputRejection { phase: "bind", reason }));
        }

        self.source_binding = self.source_binding.wrapping_add(1).max(1);
        let notification = SourceNotification::register(fd, self.source_binding);
        let pcm = self.ctx.as_ref().unwrap().pcm.0;
        // The bound source lives outside the ALSA ring. Advance only the
        // kernel's start gate; do not begin, write, or commit a ring span.
        let prestart_error = if unsafe { snd_pcm_forward(pcm, 1) } != 1 {
            Some("source_forward_failed")
        } else if unsafe { snd_pcm_start(pcm) } < 0 {
            Some("source_start_failed")
        } else {
            None
        };
        if let Some(reason) = prestart_error {
            // An error may follow scheduling. Verify a clean empty terminal
            // receipt before classifying a failed start as a refusal.
            if unsafe { snd_pcm_drop(pcm) } >= 0
                && run.status().is_ok_and(SourceStatus::no_submission)
            {
                return Err(Rejected(OutputRejection { phase: "start", reason }));
            }
            self.source_run = Some(run);
            return Err(Uncertain);
        }

        self.source_run = Some(run);
        if let Some(notification) = notification {
            eprintln!(
                "[alsa-mmap-pcm] source-pages notify registered generation={}",
                self.source.as_ref().unwrap().generation,
            );
            self.progress.source_notification.store(notification.binding, Ordering::Release);
            self.source_notification = Some(notification);
        }
        self.update_output_status(|status| {
            status.actual = Some(SOURCE_PAGES);
            status.completed_frames = run.from_frame;
            status.completion_known = false;
            status.wire_depth = run.frame_bytes as i32 * 4;
        });
        Ok(())
    }

    fn note_source_progress(
        &mut self,
        run: SourceRun,
        status: SourceStatus,
    ) -> Result<(), &'static str> {
        let submitted = run.from_frame + status.submitted_bytes / run.frame_bytes;
        let completed = run.from_frame + status.completed_prefix_bytes / run.frame_bytes;
        if submitted < self.cursor || completed < self.played {
            return Err("invalid_completion");
        }
        self.cursor = submitted;
        self.played = completed;
        self.publish_position();
        self.update_output_status(|snapshot| {
            snapshot.completed_frames = completed;
            snapshot.completion_known = true;
        });
        Ok(())
    }

    fn stop_source_pages(&mut self, run: SourceRun, mode: HaltMode) -> bool {
        let terminal = self.ctx.as_ref().ok_or("source_pcm_closed").and_then(|ctx| {
            let drop_pcm = || unsafe { snd_pcm_drop(ctx.pcm.0) >= 0 };
            if mode == HaltMode::Pause {
                run.pause_receipt(
                    run.quiesce(),
                    || SourceStatus::read(run.pcm_fd),
                    drop_pcm,
                    SOURCE_QUIESCE_TIMEOUT,
                )
            } else if drop_pcm() {
                let status = run.status()?;
                status.exact_prefix()
                    .then_some(status)
                    .ok_or("terminal_prefix_incomplete")
            } else {
                Err("drop_failed")
            }
        });
        let terminal = terminal.and_then(|status| {
            self.note_source_progress(run, status)?;
            Ok(status)
        });
        if mode == HaltMode::Pause {
            if let Some(source) = self.source.as_ref() {
                match terminal {
                    Ok(status) if status.flags & SOURCE_QUIESCED != 0 => eprintln!(
                        "[alsa-mmap-pcm] source-pages paused generation={} quiesced=true next_frame={}",
                        source.generation, self.played,
                    ),
                    Err(reason) => eprintln!(
                        "[alsa-mmap-pcm] source-pages pause unknown generation={} reason={reason}",
                        source.generation,
                    ),
                    _ => {}
                }
            }
        }
        let known = terminal.is_ok();
        if !known {
            self.update_output_status(|status| status.completion_known = false);
        }
        self.close_pcm();
        known
    }

    fn poll_source_pages(&mut self, run: SourceRun) -> Result<bool, &'static str> {
        let status = match SourceStatus::read(run.pcm_fd) {
            Ok(status) => status.validate(run.length_bytes, run.frame_bytes)?,
            Err(libc::EINTR | libc::EAGAIN) => return Ok(false),
            Err(_) => return Err("status_failed"),
        };
        self.note_source_progress(run, status)?;
        if status.error != 0 {
            return Err("device_completion_error");
        }
        if status.flags & SOURCE_COMPLETE != 0 {
            self.source_run = None;
            self.close_pcm();
            self.progress.playing.store(false, Ordering::Relaxed);
            self.source_event(EVT_EOS, "eos");
        }
        Ok(true)
    }

    fn sample_notified_source(&mut self, notification_lost: bool) {
        if let Some(run) = self.source_run {
            match self.poll_source_pages(run) {
                Err(reason) => self.source_route_error(reason),
                Ok(sampled) if notification_lost || !sampled => {
                    // A hint cannot certify completion. If we cannot consume
                    // it or validate its sample, retain the legacy sampler.
                    self.clear_source_notification();
                }
                Ok(_) => {}
            }
        }
    }

    fn source_route_error(&mut self, reason: &'static str) {
        self.halt(HaltMode::Close);
        self.resume_blocked = true;
        self.update_output_status(|status| {
            status.actual = Some(SOURCE_PAGES);
            status.completion_known = false;
        });
        self.source_event(EVT_ERROR, &format!("{SOURCE_PAGES}:{reason}"));
    }

    fn halt(&mut self, mode: HaltMode) -> bool {
        self.progress.playing.store(false, Ordering::Relaxed);
        self.fallback_delay = false;
        if let Some(run) = self.source_run.take() {
            let known = self.stop_source_pages(run, mode);
            self.cursor = self.played;
            self.publish_position();
            self.resume_blocked |= !known;
            return known;
        }
        self.cursor = self.played;
        if mode != HaltMode::Close {
            if let Some(ctx) = self.ctx.as_mut() {
                // Use drop+prepare instead of depending on optional hardware pause.
                let stopped = unsafe { snd_pcm_drop(ctx.pcm.0) };
                let prepared = unsafe { snd_pcm_prepare(ctx.pcm.0) };
                if stopped < 0 || prepared < 0 {
                    self.close_pcm();
                } else {
                    ctx.reset_start_sequence();
                }
            }
        } else {
            self.close_pcm();
        }
        self.publish_position();
        true
    }

    fn handle(&mut self, command: Command) -> Reply {
        let mut retired = None;
        let result = match command {
            Command::Load(source, config) => {
                self.halt(HaltMode::Reprepare);
                self.prepared_config = config;
                self.resume_blocked = false;
                self.cursor = 0;
                self.played = 0;
                self.publish_position();
                self.events.clear();
                let prepared = self.prepare_route(&source);
                if let Ok(mut status) = self.output_status.lock() {
                    *status = Some(PreparedOutputStatus {
                        generation: source.generation,
                        requested: config.requested(),
                        actual: None,
                        rejection: prepared.err(),
                        completed_frames: 0,
                        completion_known: false,
                        wire_depth: source.format.frame_bytes() as i32 * 4,
                    });
                }
                match prepared {
                    Ok(()) => {
                        update_mmap_thread_diagnostics(&self.diagnostics, |d| {
                            d.memlock_attempted = true;
                            d.memlock_mode = "prepared-startup-window".into();
                            d.memlock_enabled = source.startup_lock_error.is_none();
                            d.memlock_error = source
                                .startup_lock_error
                                .map(super::format_errno)
                                .unwrap_or_default();
                        });
                        retired = self.source.replace(source);
                        Ok(())
                    }
                    Err(rejection) => {
                        self.close_pcm();
                        retired = Some(source);
                        update_mmap_thread_diagnostics(&self.diagnostics, |d| d.open_failures += 1);
                        Err(config.error(rejection))
                    }
                }
            }
            Command::Play => self.start(),
            Command::Pause => {
                if self.halt(HaltMode::Pause) && !self.resume_blocked {
                    Ok(())
                } else {
                    // The caller needs the outgoing generation's pause result
                    // before another load can replace its status and events.
                    Err(format!("{}:pause_completion_unknown", self.prepared_config.requested()))
                }
            }
            Command::Seek(frame) => {
                let resume = self.progress.playing.load(Ordering::Relaxed);
                self.halt(HaltMode::Reprepare);
                self.resume_blocked = false;
                self.cursor = frame;
                self.played = frame;
                self.publish_position();
                self.update_output_status(|status| {
                    status.completed_frames = 0;
                    status.completion_known = false;
                });
                if resume {
                    self.start()
                } else {
                    Ok(())
                }
            }
            Command::SampleSourceProgress(binding) => {
                if self.source_notification.as_ref().is_some_and(|notice| notice.binding == binding) {
                    self.sample_notified_source(false);
                }
                self.progress.finish_source_sample(binding);
                Ok(())
            }
            Command::Stop | Command::Shutdown => {
                self.halt(HaltMode::Close);
                retired = self.source.take();
                if let Ok(mut status) = self.output_status.lock() {
                    *status = None;
                }
                self.resume_blocked = false;
                self.played = 0;
                self.cursor = 0;
                self.publish_position();
                Ok(())
            }
        };
        (result, retired)
    }

    fn start(&mut self) -> Result<(), String> {
        if self.progress.playing.load(Ordering::Relaxed) {
            return Ok(());
        }
        if self.resume_blocked {
            return Err(format!("{}:resume_completion_unknown", self.prepared_config.requested()));
        }
        let snapshot = self.output_status.lock()
            .ok()
            .and_then(|status| *status)
            .ok_or("no prepared output selected")?;
        if let Some(rejection) = snapshot.rejection {
            return Err(self.prepared_config.error(rejection));
        }
        let source = self.source.as_ref().ok_or("no prepared PCM loaded")?;
        let (rate, format, frames) = (source.rate, source.format, source.frames);
        if self
            .ctx
            .as_ref()
            .is_some_and(|ctx| (unsafe { snd_pcm_state(ctx.pcm.0) }) == SND_PCM_STATE_DISCONNECTED)
        {
            self.close_pcm();
        }
        self.events.clear();
        if self.cursor == frames {
            self.source_event(EVT_EOS, "eos");
            return Ok(());
        }

        match self.start_source_pages(rate, format, frames) {
            Ok(()) => {}
            Err(SourceStartFailure::Rejected(rejection)) => {
                return Err(self.reject_start(rejection));
            }
            Err(SourceStartFailure::Uncertain) => {
                self.source_route_error("start_completion_unknown");
                return Err("source-pages:start_completion_unknown".into());
            }
        }
        self.progress.playing.store(true, Ordering::Relaxed);
        Ok(())
    }

    fn reject_start(&mut self, rejection: OutputRejection) -> String {
        self.close_pcm();
        self.update_output_status(|status| {
            status.actual = None;
            status.rejection = Some(rejection);
            status.completion_known = false;
        });
        self.prepared_config.error(rejection)
    }

    fn source_event(&self, event: i32, name: &str) {
        if let Some(source) = self.source.as_ref() {
            push_thread_event(
                &self.events,
                event,
                format!("prepared:{}:{name}", source.generation),
            );
        }
    }

    fn recover_or_stop(&mut self, rc: i32) {
        if rc == -libc::EAGAIN || rc == -libc::EINTR {
            self.fallback_delay = true;
            return;
        }
        if self.source_run.is_some() {
            self.source_route_error("device_poll_failed");
            return;
        }
        let reason = match -rc {
            libc::EPIPE => {
                self.progress.xruns.fetch_add(1, Ordering::Relaxed);
                "device_xrun"
            }
            libc::ESTRPIPE => "device_suspended",
            libc::ENODEV => "device_disconnected",
            _ => "device_output_failed",
        };
        // A terminal ALSA error cannot certify how many queued frames reached
        // the device. Stop without re-preparing or moving either cursor.
        self.progress.playing.store(false, Ordering::Relaxed);
        self.fallback_delay = false;
        self.close_pcm();
        self.resume_blocked = true;
        self.update_output_status(|status| status.completion_known = false);
        self.source_event(EVT_ERROR, &format!("{}:{reason}", self.prepared_config.requested()));
    }

    fn run(mut self, rx: Receiver<Request>) {
        self.fds.push(libc::pollfd {
            fd: self.wake.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        });
        configure_mmap_thread_realtime(&self.diagnostics, self.config.priority);
        update_mmap_thread_diagnostics(&self.diagnostics, |state| state.running = true);
        'writer: loop {
            loop {
                match rx.try_recv() {
                    Ok((cmd, ack)) => {
                        let exit = matches!(cmd, Command::Shutdown);
                        let _ = ack.send(self.handle(cmd));
                        if exit {
                            break 'writer;
                        }
                    }
                    Err(mpsc::TryRecvError::Empty) => break,
                    Err(mpsc::TryRecvError::Disconnected) => break 'writer,
                }
            }
            let playing = self.progress.playing.load(Ordering::Relaxed);
            if let (true, Some(run), Some(notification)) = (playing, self.source_run, self.source_notification.as_mut()) {
                match notification.wait(self.wake.as_raw_fd(), run.pcm_fd) {
                    Ok(SourceWake::Command) => { let _ = drain_eventfd(self.wake.as_raw_fd()); }
                    Ok(SourceWake::PcmFault) => self.source_route_error("device_poll_failed"),
                    Ok(SourceWake::Status) => self.sample_notified_source(false),
                    Ok(SourceWake::NotificationLost) => self.sample_notified_source(true),
                    Err(libc::EINTR) => {}
                    Err(code) => self.recover_or_stop(-code),
                }
                continue;
            }
            let yield_device = std::mem::take(&mut self.fallback_delay);
            // A source without notification support uses the 1 ms status poll.
            // ALSA ring writability never establishes source completion.
            let fds = &mut self.fds[..1];
            let timeout = if playing { 1 } else { -1 };
            let rc = if yield_device {
                let short_wait = libc::timespec {
                    tv_sec: 0,
                    tv_nsec: 100_000,
                };
                unsafe {
                    libc::ppoll(
                        fds.as_mut_ptr(),
                        fds.len() as libc::nfds_t,
                        &short_wait,
                        ptr::null(),
                    )
                }
            } else {
                unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout) }
            };
            if rc < 0 {
                let code = io::Error::last_os_error()
                    .raw_os_error()
                    .unwrap_or(libc::EIO);
                if code == libc::EINTR {
                    continue;
                }
                self.recover_or_stop(-code);
                continue;
            }
            if self.fds[0].revents & libc::POLLIN != 0 {
                let _ = drain_eventfd(self.wake.as_raw_fd());
                continue; // prioritize queued control over device readiness
            }
            if !playing {
                continue;
            }
            if let Some(run) = self.source_run {
                if let Err(reason) = self.poll_source_pages(run) {
                    self.source_route_error(reason);
                }
                continue;
            }
            self.source_route_error("source_binding_missing");
        }
        update_mmap_thread_diagnostics(&self.diagnostics, |state| state.running = false);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn test_eventfd() -> OwnedFd {
        let fd = unsafe { libc::eventfd(0, libc::EFD_CLOEXEC | libc::EFD_NONBLOCK) };
        assert!(fd >= 0);
        unsafe { OwnedFd::from_raw_fd(fd) }
    }

    fn signal_eventfd(fd: &OwnedFd) {
        let value = 1_u64.to_ne_bytes();
        assert_eq!(
            unsafe { libc::write(fd.as_raw_fd(), value.as_ptr().cast(), value.len()) },
            value.len() as isize,
        );
    }

    #[test]
    fn source_notice_has_the_signed_eventfd_uapi_and_old_failure_is_optional() {
        assert_eq!(SOURCE_NOTIFY, libc::_IOW::<i32>(b'A' as u32, 0xff));
        assert!(SourceNotification::register(-1, 1).is_none());
    }

    #[test]
    fn source_notice_prioritizes_commands_without_losing_pending_completion() {
        let command = test_eventfd();
        let mut notice = SourceNotification::new(test_eventfd(), 7);
        assert_eq!(notice.timeout_ms(), 0);
        signal_eventfd(&notice.event);
        signal_eventfd(&command);
        assert_eq!(notice.wait(command.as_raw_fd(), -1), Ok(SourceWake::Command));
        assert_eq!(notice.timeout_ms(), 0);
        drain_eventfd(command.as_raw_fd()).unwrap();
        assert_eq!(notice.wait(command.as_raw_fd(), -1), Ok(SourceWake::Status));
        assert_eq!(notice.timeout_ms(), -1);
        assert_eq!(drain_eventfd(notice.event.as_raw_fd()), Ok(false));
        // A terminal transition after the earlier read remains a new wake.
        signal_eventfd(&notice.event);
        assert_eq!(notice.wait(command.as_raw_fd(), -1), Ok(SourceWake::Status));
        assert_eq!(drain_eventfd(notice.event.as_raw_fd()), Ok(false));
    }

    #[test]
    fn source_notice_initial_fence_reads_status_before_waiting_indefinitely() {
        let command = test_eventfd();
        let mut notice = SourceNotification::new(test_eventfd(), 9);
        assert_eq!(notice.timeout_ms(), 0);
        assert_eq!(notice.wait(command.as_raw_fd(), -1), Ok(SourceWake::Status));
        assert_eq!(notice.timeout_ms(), -1);
    }

    #[test]
    fn source_notice_prioritizes_commands_and_treats_pcm_hangup_as_a_fault() {
        let command = test_eventfd();
        let mut notice = SourceNotification::new(test_eventfd(), 7);
        let mut pipe = [-1; 2];
        assert_eq!(unsafe { libc::pipe2(pipe.as_mut_ptr(), libc::O_CLOEXEC) }, 0);
        let pcm = unsafe { OwnedFd::from_raw_fd(pipe[0]) };
        let peer = unsafe { OwnedFd::from_raw_fd(pipe[1]) };
        signal_eventfd(&notice.event);
        signal_eventfd(&command);
        drop(peer);
        assert_eq!(notice.wait(command.as_raw_fd(), pcm.as_raw_fd()), Ok(SourceWake::Command));
        drain_eventfd(command.as_raw_fd()).unwrap();
        assert_eq!(notice.wait(command.as_raw_fd(), pcm.as_raw_fd()), Ok(SourceWake::PcmFault));
        assert_eq!(drain_eventfd(notice.event.as_raw_fd()), Ok(true));
    }

    #[test]
    fn source_notice_does_not_wake_on_writable_pcm() {
        let command = test_eventfd();
        let writable_pcm = test_eventfd();
        let mut notice = SourceNotification::new(test_eventfd(), 7);
        assert_eq!(notice.wait(command.as_raw_fd(), writable_pcm.as_raw_fd()), Ok(SourceWake::Status));
        assert_eq!(notice.timeout_ms(), -1);
        let (waiting, entered) = mpsc::channel();
        let (result, completed) = mpsc::channel();
        thread::scope(|scope| {
            scope.spawn(|| {
                waiting.send(()).unwrap();
                result.send(notice.wait(command.as_raw_fd(), writable_pcm.as_raw_fd())).unwrap();
            });
            entered.recv().unwrap();
            let early = completed.recv_timeout(Duration::from_millis(20));
            signal_eventfd(&command);
            assert_eq!(early, Err(mpsc::RecvTimeoutError::Timeout));
            assert_eq!(completed.recv_timeout(Duration::from_secs(1)).unwrap(), Ok(SourceWake::Command));
        });
    }

    #[test]
    fn a_demand_sample_only_checks_the_live_notified_binding() {
        let mut writer = test_writer();
        writer.source_run = Some(SourceRun {
            pcm_fd: -1, from_frame: 0, frame_bytes: 8, length_bytes: 256,
        });
        writer.source_notification = Some(SourceNotification::new(test_eventfd(), 17));
        writer.progress.source_notification.store(17, Ordering::Release);
        writer.progress.playing.store(true, Ordering::Relaxed);

        writer.handle(Command::SampleSourceProgress(16)).0.unwrap();
        assert!(writer.progress.playing.load(Ordering::Relaxed));
        assert!(writer.source_run.is_some());
        // STATUS on this synthetic invalid PCM is a real failure, not EOS.
        writer.handle(Command::SampleSourceProgress(17)).0.unwrap();
        assert!(writer.source_run.is_none());
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
        assert_eq!(writer.progress.source_notification.load(Ordering::Acquire), 0);
        assert!(writer.resume_blocked);
    }

    #[test]
    fn duplicate_demand_samples_keep_one_slot_even_across_binding_replacement() {
        let mut writer = test_writer();
        writer.source_notification = Some(SourceNotification::new(test_eventfd(), 17));
        writer.progress.source_notification.store(17, Ordering::Release);
        assert_eq!(writer.progress.claim_source_sample(), Some(17));
        assert_eq!(writer.progress.claim_source_sample(), None);
        writer.clear_source_notification();
        assert_eq!(writer.progress.claim_source_sample(), None);
        writer.source_notification = Some(SourceNotification::new(test_eventfd(), 18));
        writer.progress.source_notification.store(18, Ordering::Release);
        assert_eq!(writer.progress.claim_source_sample(), Some(18));
        writer.handle(Command::SampleSourceProgress(17)).0.unwrap();
        assert_eq!(writer.progress.claim_source_sample(), None);
        writer.handle(Command::SampleSourceProgress(18)).0.unwrap();
        assert_eq!(writer.progress.claim_source_sample(), Some(18));
    }

    #[test]
    fn source_pages_request_cannot_play_unbound_stock_pcm() {
        let file = raw_pcm_file(43 * SampleFormat::S16Le.frame_bytes(), true);
        let pcm = PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 2, 43, 91, SampleFormat::S16Le)
            .unwrap();
        let mut output = DirectOutput::new_with_profiles(null_config(4_000, 2_000), PreparedProfiles::default())
            .unwrap();
        assert_eq!(
            output.load(pcm, PreparedOutputConfig::SourcePages),
            Err("source-pages:unsupported_output".into())
        );
        let status = output.output_status().unwrap();
        assert_eq!((status.generation, status.requested, status.actual), (91, SOURCE_PAGES, None));
        assert_eq!(status.rejection, Some(OutputRejection::prepare("unsupported_output")));
        assert_eq!((status.completed_frames, status.completion_known), (0, false));
        assert_eq!(output.play(), Err("source-pages:unsupported_output".into()));
        assert!(!output.is_playing());
        assert_eq!(output.diagnostic_fields(), (0, 0, 0));
        assert!(output.events.drain().is_empty());
    }

    #[test]
    fn prepared_abi_only_accepts_source_pages() {
        for (buffer, period) in [(0, 0), (4_000, 2_000), (6_000, 1_500)] {
            assert_eq!(
                PreparedOutputConfig::from_abi(0, buffer, period),
                Some(PreparedOutputConfig::SourcePages)
            );
            for mode in [-1, 1, 2] {
                assert_eq!(PreparedOutputConfig::from_abi(mode, buffer, period), None);
            }
        }
    }

    // The null device cannot bind pages. Model an admitted source so these
    // tests can inject a missing device or synthetic completion receipts.
    fn admitted_source(writer: &mut Writer, source: PreparedPcm) {
        let (result, retired) = writer.handle(Command::Load(source, PreparedOutputConfig::SourcePages));
        assert_eq!(result, Err("source-pages:unsupported_output".into()));
        writer.source = Some(retired.unwrap());
        writer.update_output_status(|status| status.rejection = None);
    }

    #[test]
    fn play_fails_closed_if_admitted_source_route_is_unavailable_at_start() {
        let mut writer = test_writer();
        let file = raw_pcm(43, true);
        let source = PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 2, 43, 52, SampleFormat::S32Le)
            .unwrap();
        admitted_source(&mut writer, source);

        assert_eq!(writer.handle(Command::Play).0, Err("source-pages:unsupported_output".into()));
        assert!(writer.ctx.is_none() && writer.source_run.is_none());
        assert!(writer.events.drain().is_empty());
        assert_eq!(writer.output_status.lock().unwrap().unwrap().rejection,
                   Some(OutputRejection::prepare("unsupported_output")));
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
    }

    #[test]
    fn source_page_completion_requires_consistent_aligned_prefix() {
        let good = SourceStatus { submitted_bytes: 40, completed_prefix_bytes: 40, error: 0, flags: SOURCE_COMPLETE };
        assert!(good.validate(40, 8).is_ok());
        for status in [
            SourceStatus { completed_prefix_bytes: 32, ..good },
            SourceStatus { completed_prefix_bytes: 41, ..good },
            SourceStatus { completed_prefix_bytes: 39, flags: 0, ..good },
            SourceStatus { submitted_bytes: 48, flags: 0, ..good },
            SourceStatus { flags: SOURCE_COMPLETE | SOURCE_UNCERTAIN, ..good },
        ] {
            assert!(status.validate(40, 8).is_err());
        }
    }

    #[test]
    fn source_page_status_accepts_only_exact_quiesced_prefixes() {
        let quiesced = SourceStatus {
            submitted_bytes: 32,
            completed_prefix_bytes: 32,
            error: 0,
            flags: 4,
        };
        assert!(quiesced.validate(40, 8).is_ok());
        let complete = SourceStatus { flags: 4 | SOURCE_COMPLETE, ..quiesced };
        assert!(complete.validate(32, 8).is_ok());
        for status in [
            SourceStatus { completed_prefix_bytes: 24, ..quiesced },
            SourceStatus { error: -libc::EIO, ..quiesced },
            SourceStatus { flags: 4 | SOURCE_UNCERTAIN, ..quiesced },
        ] {
            assert!(status.validate(40, 8).is_err());
        }
    }

    #[test]
    fn source_page_pause_rebinds_from_each_absolute_confirmed_frame() {
        let mut writer = test_writer();
        let total_frames = 96;
        let file = raw_pcm(total_frames, true);
        let source = PreparedPcm::new_with_format(
            file.as_raw_fd(), 192_000, 2, total_frames, 7, SampleFormat::S32Le,
        ).unwrap();
        admitted_source(&mut writer, source);
        writer.update_output_status(|status| {
            status.actual = Some(SOURCE_PAGES);
        });
        writer.cursor = 29;
        writer.played = 29;
        for (advance, next_frame) in [(7, 36), (13, 49)] {
            let run = SourceRun {
                pcm_fd: -1,
                from_frame: writer.cursor,
                frame_bytes: 8,
                length_bytes: (total_frames - writer.cursor) * 8,
            };
            let quiesced = SourceStatus {
                submitted_bytes: advance * 8,
                completed_prefix_bytes: advance * 8,
                error: 0,
                flags: SOURCE_QUIESCED,
            };
            let pending = SourceStatus { completed_prefix_bytes: 16, flags: 0, ..quiesced };
            let mut receipts = [Err(libc::EINTR), Ok(pending), Ok(quiesced), Ok(quiesced)].into_iter();
            let calls = std::cell::RefCell::new(Vec::new());
            let terminal = run.pause_receipt(
                Ok(()),
                || {
                    calls.borrow_mut().push("status");
                    receipts.next().unwrap()
                },
                || {
                    calls.borrow_mut().push("drop");
                    true
                },
                Duration::from_secs(1),
            ).unwrap();
            assert_eq!(calls.into_inner(), ["status", "status", "status", "drop", "status"]);
            writer.note_source_progress(run, terminal).unwrap();
            assert_eq!((writer.cursor, writer.played), (next_frame, next_frame));
            let status = writer.output_status.lock().unwrap().unwrap();
            assert_eq!(status.generation, 7);
            assert_eq!(status.actual, Some(SOURCE_PAGES));
            assert_eq!(status.completed_frames, next_frame);
            assert!(status.completion_known);
            let resume = SourceRun {
                from_frame: writer.cursor,
                length_bytes: (total_frames - writer.cursor) * 8,
                ..run
            }.binding(17);
            assert_eq!(resume.offset_bytes, next_frame * 8);
            assert_eq!(resume.length_bytes, (total_frames - next_frame) * 8);
        }
    }

    #[test]
    fn source_page_pause_cancels_without_trusting_missing_or_changed_receipts() {
        let run = SourceRun { pcm_fd: -1, from_frame: 20, frame_bytes: 8, length_bytes: 64 };
        let quiet = SourceStatus {
            submitted_bytes: 32, completed_prefix_bytes: 32, error: 0, flags: SOURCE_QUIESCED,
        };
        let unconfirmed = SourceStatus { completed_prefix_bytes: 24, flags: 0, ..quiet };
        let changed = SourceStatus { submitted_bytes: 40, completed_prefix_bytes: 40, ..quiet };
        let cases: &[(&[Result<SourceStatus, i32>], Duration, &str)] = &[
            (&[], Duration::ZERO, "quiesce_timeout"),
            (&[Err(libc::ENODEV)], Duration::from_secs(1), "quiesce_status_failed"),
            (&[Ok(SourceStatus { flags: SOURCE_UNCERTAIN, ..unconfirmed })],
             Duration::from_secs(1), "completion_uncertain"),
            (&[Ok(unconfirmed), Ok(SourceStatus { submitted_bytes: 24, completed_prefix_bytes: 24, ..quiet })],
             Duration::from_secs(1), "quiesce_counter_regressed"),
            (&[Ok(quiet), Ok(changed)], Duration::from_secs(1), "terminal_receipt_changed"),
            (&[Ok(quiet), Ok(SourceStatus { flags: 0, ..quiet })],
             Duration::from_secs(1), "terminal_receipt_changed"),
        ];
        for &(receipts, timeout, expected) in cases {
            let mut receipts = receipts.iter().copied();
            let mut dropped = false;
            assert_eq!(run.pause_receipt(
                Ok(()), || receipts.next().expect("unexpected STATUS read"),
                || { dropped = true; true }, timeout,
            ), Err(expected));
            assert!(dropped);
        }
    }

    #[test]
    fn source_page_pause_on_legacy_driver_needs_a_known_post_drop_prefix() {
        let run = SourceRun { pcm_fd: -1, from_frame: 13, frame_bytes: 8, length_bytes: 64 };
        let exact = SourceStatus { submitted_bytes: 32, completed_prefix_bytes: 32, error: 0, flags: 0 };
        for error in [libc::ENOTTY, libc::ENOSYS, libc::EOPNOTSUPP] {
            let dropped = std::cell::Cell::new(false);
            assert_eq!(run.pause_receipt(
                Err(error), || { assert!(dropped.get()); Ok(exact) },
                || { dropped.set(true); true }, Duration::ZERO,
            ), Ok(exact));
        }
        assert_eq!(run.pause_receipt(
            Err(libc::ENOTTY), || Ok(SourceStatus { completed_prefix_bytes: 24, ..exact }),
            || true, Duration::ZERO,
        ), Err("terminal_prefix_incomplete"));
        assert_eq!(run.pause_receipt(
            Err(libc::EIO), || panic!("failed gate must not accept a receipt"),
            || true, Duration::ZERO,
        ), Err("quiesce_ioctl_failed"));
    }

    #[test]
    fn source_page_status_preserves_full_64_bit_lengths() {
        let bytes = 5_529_600_000;
        let status = SourceStatus {
            submitted_bytes: bytes,
            completed_prefix_bytes: bytes,
            error: 0,
            flags: SOURCE_COMPLETE,
        };
        assert_eq!(std::mem::size_of::<SourceBind>(), 24);
        assert_eq!(std::mem::size_of::<SourceStatus>(), 24);
        assert_eq!(status.validate(bytes, 8).unwrap().completed_prefix_bytes, bytes);
        assert!(!status.no_submission());
        assert!(SourceStatus::default().no_submission());
    }

    fn test_writer() -> Writer {
        let fd = unsafe { libc::eventfd(0, libc::EFD_CLOEXEC | libc::EFD_NONBLOCK) };
        assert!(fd >= 0);
        Writer {
            config: null_config(4_000, 2_000),
            profiles: PreparedProfiles::default(),
            prepared_config: PreparedOutputConfig::default(),
            wake: Arc::new(unsafe { OwnedFd::from_raw_fd(fd) }),
            progress: Arc::new(Progress::default()),
            diagnostics: MmapThreadDiagnosticsHandle::default(),
            events: ThreadEventQueue::default(),
            source: None,
            ctx: None,
            output_status: Arc::new(Mutex::new(None)),
            source_run: None,
            source_notification: None,
            source_binding: 0,
            resume_blocked: false,
            fds: vec![libc::pollfd { fd, events: libc::POLLIN, revents: 0 }],
            cursor: 0,
            played: 0,
            fallback_delay: false,
        }
    }

    #[test]
    fn pause_reports_unknown_completion_before_another_track_can_load() {
        let mut writer = test_writer();
        let file = raw_pcm(432, true);
        let old = PreparedPcm::new_with_format(
            file.as_raw_fd(), 192_000, 2, 432, 2, SampleFormat::S32Le,
        ).unwrap();
        admitted_source(&mut writer, old);
        // Model the output becoming unavailable before it returns a terminal receipt.
        writer.source_run = Some(SourceRun {
            pcm_fd: -1,
            from_frame: 0,
            length_bytes: 432 * FRAME_BYTES as u64,
            frame_bytes: FRAME_BYTES as u64,
        });
        writer.update_output_status(|status| {
            status.requested = SOURCE_PAGES;
            status.actual = Some(SOURCE_PAGES);
            status.completed_frames = 200;
            status.completion_known = true;
        });
        writer.played = 200;
        writer.progress.playing.store(true, Ordering::Relaxed);

        assert_eq!(
            writer.handle(Command::Pause).0,
            Err("source-pages:pause_completion_unknown".into()),
        );
        let status = writer.output_status.lock().unwrap().unwrap();
        assert_eq!(
            (status.generation, status.actual, status.completed_frames),
            (2, Some(SOURCE_PAGES), 200),
        );
        assert!(!status.completion_known);
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
        assert_eq!(
            writer.handle(Command::Play).0,
            Err("source-pages:resume_completion_unknown".into()),
        );
        assert_eq!(
            writer.handle(Command::Pause).0,
            Err("source-pages:pause_completion_unknown".into()),
        );

        let next = PreparedPcm::new_with_format(
            file.as_raw_fd(), 96_000, 2, 432, 3, SampleFormat::S32Le,
        ).unwrap();
        assert_eq!(
            writer.handle(Command::Load(next, PreparedOutputConfig::SourcePages)).0,
            Err("source-pages:unsupported_output".into())
        );
        let status = writer.output_status.lock().unwrap().unwrap();
        assert_eq!((status.generation, writer.played), (3, 0));
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
        assert_eq!(writer.handle(Command::Play).0, Err("source-pages:unsupported_output".into()));
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
    }

    #[test]
    fn source_page_failure_requires_an_explicit_seek_before_restart() {
        let mut writer = test_writer();
        let source = raw_pcm(43, true);
        let source = PreparedPcm::new_with_format(
            source.as_raw_fd(), 48_000, 2, 43, 2, SampleFormat::S32Le,
        ).unwrap();
        admitted_source(&mut writer, source);
        writer.source_route_error("completion_uncertain");
        assert_eq!(
            writer.handle(Command::Play).0,
            Err("source-pages:resume_completion_unknown".into()),
        );
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
        let status = writer.output_status.lock().unwrap().unwrap();
        assert_eq!(status.actual, Some(SOURCE_PAGES));
        assert!(!status.completion_known);
        writer.handle(Command::Seek(11)).0.unwrap();
        assert_eq!(writer.played, 11);
        assert_eq!(writer.handle(Command::Play).0, Err("source-pages:unsupported_output".into()));
        assert!(!writer.progress.playing.load(Ordering::Relaxed));
    }

    fn raw_pcm(frames: u64, sealed: bool) -> File {
        raw_pcm_file(frames as usize * FRAME_BYTES, sealed)
    }

    fn raw_pcm_file(size: usize, sealed: bool) -> File {
        let fd = unsafe {
            libc::memfd_create(
                b"pcm-test\0".as_ptr().cast(),
                libc::MFD_ALLOW_SEALING | libc::MFD_CLOEXEC,
            )
        };
        assert!(fd >= 0);
        let mut file = unsafe { File::from_raw_fd(fd) };
        file.write_all(&vec![0x6a; size]).unwrap();
        if sealed {
            let seals =
                libc::F_SEAL_WRITE | libc::F_SEAL_SHRINK | libc::F_SEAL_GROW | libc::F_SEAL_SEAL;
            assert_eq!(unsafe { libc::fcntl(fd, libc::F_ADD_SEALS, seals) }, 0);
        }
        file
    }

    #[test]
    fn prepared_pcm_seal_length_and_lifetime() {
        let source = raw_pcm(43, true);
        let format = SampleFormat::S32Le;
        assert!(PreparedPcm::new_with_format(source.as_raw_fd(), 44_100, 2, 42, 1, format).is_err());
        assert!(PreparedPcm::new_with_format(source.as_raw_fd(), 44_100, 1, 43, 1, format).is_err());
        assert!(PreparedPcm::new_with_format(raw_pcm(43, false).as_raw_fd(), 44_100, 2, 43, 1, format).is_err());
        let pcm = PreparedPcm::new_with_format(source.as_raw_fd(), 44_100, 2, 43, 1, format).unwrap();
        drop(source);
        assert_eq!(pcm.file.metadata().unwrap().len(), 43 * FRAME_BYTES as u64);
        assert_eq!(pcm.span(42, 1), [0x6a; FRAME_BYTES]);
    }

    #[test]
    fn raw_frame_sizes_are_not_bound_by_riff() {
        assert_eq!(pcm_bytes(192_000 * 3_600, FRAME_BYTES).unwrap(), 5_529_600_000);
        assert!(pcm_bytes(u64::MAX, FRAME_BYTES).is_err());
        assert!(pcm_bytes(0, FRAME_BYTES).is_err());
    }

    #[test]
    fn narrow_pcm_lengths_and_offsets_use_each_samples_packed_width() {
        for (format, frame_bytes) in [(SampleFormat::S16Le, 4), (SampleFormat::S24Le, 6)] {
            let file = raw_pcm_file(3 * frame_bytes, true);
            let pcm = PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 2, 3, 7, format).unwrap();
            assert_eq!(pcm.span(2, 1), vec![0x6a; frame_bytes]);
            assert!(PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 2, 4, 7, format).is_err());
            assert!(PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 1, 3, 7, format).is_err());
            assert!(PreparedPcm::new_with_format(file.as_raw_fd(), 48_000, 2, u64::MAX, 7, format).is_err());
            let unsealed = raw_pcm_file(3 * frame_bytes, false);
            assert!(PreparedPcm::new_with_format(unsealed.as_raw_fd(), 48_000, 2, 3, 7, format).is_err());
        }
    }

    #[test]
    fn family_profile_requires_both_supported_values() {
        let values = [
            (None, None),
            (None, Some("1500")),
            (Some("1610"), None),
            (Some("1600"), Some("1500")),
            (Some("1610"), Some("1600")),
            (Some("1610"), Some("1.750")),
        ];
        for (period_441, period_48) in values {
            assert!(FamilyPeriods::from_values(period_441, period_48).is_none());
        }
        for period_48 in ["1500", "1750"] {
            assert!(FamilyPeriods::from_values(Some("1610"), Some(period_48)).is_some());
        }
    }

    #[test]
    fn unconfigured_prepared_rates_keep_the_legacy_geometry() {
        let config = OutputConfig {
            device: "null".into(),
            buffer_us: 4_000,
            period_us: 2_000,
            priority: 0,
        };
        assert!(matches!(
            config.frame_request(44_100, None),
            (88, MmapBufferSize::Near(176))
        ));
        let family = FamilyPeriods::from_values(Some("1610"), Some("1750"));
        assert!(matches!(
            config.frame_request(32_000, family),
            (64, MmapBufferSize::Near(128))
        ));
        let one_short = OutputConfig {
            buffer_us: 9_659,
            period_us: 1_610,
            ..config
        };
        assert!(matches!(
            one_short.frame_request(44_100, None),
            (71, MmapBufferSize::Near(425))
        ));
    }

    #[test]
    #[ignore = "requires SROVA_PREPARED_PCM_PERIOD_441_US and SROVA_PREPARED_PCM_PERIOD_48_US"]
    fn opt_in_family_profiles_negotiate_four_periods_at_prepared_rates() {
        assert_eq!(
            std::env::var("SROVA_PREPARED_PCM_PERIOD_441_US").as_deref(),
            Ok("1610")
        );
        let period_48 = std::env::var("SROVA_PREPARED_PCM_PERIOD_48_US").unwrap();
        let periods_at_48 = match period_48.as_str() {
            "1500" => [72, 144, 288],
            "1750" => [84, 168, 336],
            _ => panic!("test requires either 1500 or 1750 µs for the 48 kHz family"),
        };
        let file = raw_pcm(1, true);
        let mut output = DirectOutput::new(OutputConfig {
            device: "null".into(),
            buffer_us: 4_000,
            period_us: 2_000,
            priority: 0,
        })
        .unwrap();
        let rates_and_periods = [
            (44_100, 71),
            (48_000, periods_at_48[0]),
            (88_200, 142),
            (96_000, periods_at_48[1]),
            (176_400, 284),
            (192_000, periods_at_48[2]),
        ];
        for (rate, period) in rates_and_periods {
            let pcm =
                PreparedPcm::new_with_format(file.as_raw_fd(), rate, 2, 1, 1, SampleFormat::S32Le)
                    .unwrap();
            assert_eq!(output.load(pcm, PreparedOutputConfig::SourcePages), Err("source-pages:unsupported_output".into()));
            let actual = output.diagnostics.lock().unwrap();
            assert_eq!(
                (
                    actual.negotiated_rate,
                    actual.period_frames,
                    actual.buffer_frames
                ),
                (rate, period, period * 4)
            );
        }
    }

    #[test]
    #[ignore = "requires SROVA_PREPARED_PCM_FRAME_PROFILES"]
    fn opt_in_integer_profiles_negotiate_exact_geometry_at_prepared_rates() {
        let mut output = DirectOutput::new(OutputConfig {
            device: "null".into(),
            buffer_us: 4_000,
            period_us: 2_000,
            priority: 0,
        })
        .unwrap();
        let rate_profiles = [
            (44_100, 21, 7),
            (48_000, 20, 8),
            (88_200, 42, 7),
            (96_000, 40, 8),
            (176_400, 84, 7),
            (192_000, 80, 8),
            (44_100, 21, 7),
        ];
        for (rate, period, count) in rate_profiles {
            assert_null_geometry(&mut output, rate, period, period * count);
        }
    }

    fn assert_null_geometry(output: &mut DirectOutput, rate: u32, period: usize, buffer: usize) {
        let file = raw_pcm(1, true);
        let pcm = PreparedPcm::new_with_format(file.as_raw_fd(), rate, 2, 1, 1, SampleFormat::S32Le)
            .unwrap();
        assert_eq!(output.load(pcm, PreparedOutputConfig::SourcePages), Err("source-pages:unsupported_output".into()));
        let actual = output.diagnostics.lock().unwrap();
        assert_eq!(
            (actual.negotiated_rate, actual.period_frames, actual.buffer_frames),
            (rate, period, buffer)
        );
    }

    #[test]
    fn integer_frame_profiles_reject_invalid_and_duplicate_rows() {
        for value in [
            "",
            "44100",
            "44100:71",
            "0:71x6",
            "2147483648:71x6",
            "44100:0x6",
            "44100:71x1",
            "44100:4294967295x2",
            "44100:71x6,44100:71x4",
        ] {
            assert!(parse_rate_overrides(value, FrameProfile::parse).is_err(), "{value}");
        }
    }

    fn null_config(buffer_us: i32, period_us: i32) -> OutputConfig {
        OutputConfig {
            device: "null".into(),
            buffer_us,
            period_us,
            priority: 0,
        }
    }

    fn frame_profiles(rows: &str) -> PreparedProfiles {
        PreparedProfiles {
            frame_profiles: parse_rate_overrides(rows, FrameProfile::parse).unwrap(),
            ..PreparedProfiles::default()
        }
    }

    #[test]
    fn integer_four_period_profiles_use_the_prepared_rate() {
        let mut output = DirectOutput::new_with_profiles(
            null_config(4_000, 2_000),
            frame_profiles("44100:71x4,48000:72x4,88200:142x4,96000:144x4,176400:284x4,192000:288x4"),
        )
        .unwrap();
        for (rate, period) in [
            (44_100, 71),
            (48_000, 72),
            (88_200, 142),
            (96_000, 144),
            (176_400, 284),
            (192_000, 288),
            (44_100, 71),
        ] {
            assert_null_geometry(&mut output, rate, period, period * 4);
        }
    }

    #[test]
    fn integer_six_periods_and_legacy_one_short_buffer() {
        let mut exact = DirectOutput::new_with_profiles(
            null_config(4_000, 2_000),
            frame_profiles("44100:71x6"),
        )
        .unwrap();
        assert_null_geometry(&mut exact, 44_100, 71, 426);
        assert_null_geometry(&mut exact, 48_000, 96, 192);
        let mut legacy = DirectOutput::new_with_profiles(
            null_config(9_659, 1_610),
            PreparedProfiles::default(),
        )
        .unwrap();
        assert_null_geometry(&mut legacy, 44_100, 71, 425);
    }

    #[test]
    fn unsupported_exact_geometry_falls_back_at_the_same_prepared_rate() {
        // ALSA null rejects this count during hw-param refinement.
        let mut profiles = frame_profiles("192000:1x1000000000");
        let mut output = DirectOutput::new_with_profiles(
            null_config(4_000, 2_000),
            frame_profiles("192000:1x1000000000"),
        )
        .unwrap();
        assert_null_geometry(&mut output, 192_000, 384, 768);

        profiles.family_periods = FamilyPeriods::from_values(Some("1610"), Some("1500"));
        let mut output =
            DirectOutput::new_with_profiles(null_config(4_000, 2_000), profiles).unwrap();
        assert_null_geometry(&mut output, 192_000, 288, 1152);
    }

    #[test]
    fn exact_ring_allows_short_contiguous_writes() {
        let mut ctx = AlsaMmapCtx::open(
            "null",
            192_000,
            80,
            MmapBufferSize::ExactPeriods(8),
            SND_PCM_FORMAT_S32_LE,
            FRAME_BYTES,
            "S32_LE",
            SND_PCM_NONBLOCK,
        )
        .unwrap();
        let frames = ctx.buffer_frames - 5;
        assert_eq!(
            ctx.commit_frames(&vec![0; frames * FRAME_BYTES], frames),
            Ok(frames)
        );
        assert_eq!(ctx.commit_frames(&[0; 8 * FRAME_BYTES], 8), Ok(5));
    }
}
