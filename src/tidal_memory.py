#!/usr/bin/env python3
"""Prepare full TIDAL tracks in memory for headless playback."""

from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
import errno
import fcntl
import heapq
from contextlib import contextmanager, ExitStack, nullcontext
from hashlib import sha256
import hmac
import http.client
import json
import shutil
import logging
import os
from pathlib import Path
import re
import select
import socket
import ssl
import struct
from stat import S_ISREG
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4
from weakref import ref
import xml.etree.ElementTree as ET


LOG = logging.getLogger(__name__)
AUDIO_RAM_BYTES = 4 * 1024**3
SYSTEM_RESERVE_BYTES = 2 * 1024**3
BORROW_AVAILABLE_RESERVE_BYTES = 3 * 1024**3
BORROW_FREE_RESERVE_BYTES = 2 * 1024**3
MAX_WAV_BYTES = (1 << 32) - 1
MAX_PART_BYTES = 32 * 1024**2
PCM_WORKSPACE_BYTES = 16 * 1024**2
PCM_DURATION_SLACK_SECONDS = 2
PCM_LIMITS = tuple(n * 1024**3 for n in (1, 2, 3, 4))
PREPARED_RATES = (44100, 48000, 88200, 96000, 176400, 192000)
PREPARED_SAMPLE_BYTES = {'S16LE': 2, 'S32LE': 4}
WORKERS = 3
PARKED_RESELECTION_WINDOW_SECONDS = 0.2
SOURCE_REPRESENTATION_VERSION = 1
SOURCE_REUSE_SECONDS = 600
REPLACEMENT_HANDOFF_SECONDS = 15
MAX_SHARED_SOURCES = 8


class MediaRouteError(ConnectionError):
    """Rust media transfer exhausted the selected route. No URL or grant."""

    def __init__(self, *args, single_use_flac=False):
        super().__init__(*args)
        self.single_use_flac = single_use_flac


class CatalogNetworkError(ConnectionError):
    """A transport interruption during the catalog read, before any media grant."""


class InvalidRecordingError(ValueError):
    """The selected recording cannot produce verified native PCM."""


class AudioCapacityError(Exception):
    """The selected audio cannot fit alongside protected recordings."""

    def __init__(self, message, required=None, shortfall=0):
        super().__init__(message)
        self.required = required
        self.shortfall = shortfall


class CatalogTrackUnavailable(Exception):
    """The provider could not find the selected track in its catalog."""


class NoLosslessSource(Exception):
    """All requested lossless tiers independently returned full lossy audio."""


class ForegroundResolutionRequired(Exception):
    """Legacy v1 may materialize an MPD. Only try it in a preparation window."""

    def __init__(self, *, scope=None, resume=None, verify_track=None, aac_offer=None):
        super().__init__()
        self.scope = scope
        self.resume = resume
        self.verify_track = verify_track
        self.aac_offer = aac_offer


class SourceFlight(Future):
    """Subscriber guards are registered under MemoryCache._source_lock."""

    def __init__(self):
        super().__init__()
        self.subscribers = {}


def _source_error(stage, kind, track_id):
    """Only a failed catalog lookup can mark a queue item as deleted."""
    if kind == 'not_found' and stage == 'catalog':
        return CatalogTrackUnavailable(f'TIDAL catalog track {track_id} not found')
    if kind == 'network':
        return ConnectionError(f'TIDAL {stage} network request failed')
    reason = {
        'auth': 'authorization failed, sign in again',
        'permission': 'playback permission denied',
        'rate_limit': 'rate limit reached, retry later',
        'server': 'service unavailable',
        'not_found': 'playback source not found',
    }.get(kind)
    if reason:
        return ValueError(f'TIDAL {stage} {reason}')
    return None


class CachedPreparedUnavailable(Exception):
    """A verified prepared selection is no longer eligible for playback."""


class CachedAacOfferUnconfirmed(ValueError):
    """The current offer does not prove that previously cached AAC still applies."""


class InvalidCachedFlac(ValueError):
    """Positive evidence that the cached recording conflicts with the selected format."""


def is_network_interruption(error):
    if isinstance(error, HTTPError):
        return False
    if isinstance(error, URLError):
        error = error.reason
    if isinstance(error, ssl.SSLError):
        return False
    if isinstance(error, (ConnectionError, TimeoutError, socket.gaierror, http.client.IncompleteRead)):
        return True
    if isinstance(error, OSError) and error.errno in (
        errno.ENETDOWN, errno.ENETUNREACH, errno.EHOSTUNREACH,
    ):
        return True
    from requests.exceptions import ConnectionError as RequestsConnectionError, SSLError, Timeout

    return isinstance(error, (RequestsConnectionError, Timeout)) and not isinstance(error, SSLError)


class StorageLimitConflict(Exception):
    """The cache changed or deletion has not been confirmed."""


def _cgroup_memory_headroom(membership, root):
    try:
        group = next((Path(line[3:]) for line in membership.read_text().splitlines()
                      if line.startswith('0::')), None)
    except FileNotFoundError:
        return None
    if group is None or not group.is_absolute() or '..' in group.parts:
        return None

    directory = root / group.relative_to('/')
    headroom = []
    for path in (directory, *directory.parents):
        limits = []
        try:
            for name in ('memory.max', 'memory.high'):
                try:
                    value = (path / name).read_text().strip()
                except FileNotFoundError:
                    continue
                if value != 'max':
                    limits.append(int(value))
            if limits:
                usage = int((path / 'memory.current').read_text())
                headroom.append(min(limits) - usage)
        except (OSError, ValueError):
            return 0
        if path == root:
            break
    return min(headroom, default=None)


def system_headroom(*, available_reserve=SYSTEM_RESERVE_BYTES, free_reserve=None,
                    meminfo=Path('/proc/meminfo'), membership=Path('/proc/self/cgroup'),
                    cgroup_root=Path('/sys/fs/cgroup')):
    reserves = {'MemAvailable': available_reserve}
    if free_reserve is not None:
        reserves['MemFree'] = free_reserve
    available = {}
    with meminfo.open() as info:
        for line in info:
            name, _, value = line.partition(':')
            if name in reserves:
                available[name] = int(value.split()[0]) * 1024
    headroom = min(available.get(name, 0) - reserve for name, reserve in reserves.items())
    cgroup = _cgroup_memory_headroom(membership, cgroup_root)
    return max(0, min(headroom, cgroup) if cgroup is not None else headroom)


class Cancelled(Exception):
    pass


def check_current(current):
    if not current():
        raise Cancelled('TIDAL selection changed')


def provider_url(url):
    p = urlsplit(url)
    host = p.hostname or ''
    return p.scheme == 'https' and (host == 'tidal.com' or host.endswith('.tidal.com'))


@dataclass
class DashInitialization:
    lock: threading.Lock = field(default_factory=threading.Lock)
    data: bytes | None = field(default=None, repr=False)
    init_requested: bool = False
    media_requested: bool = False
    revoked: bool = False


@dataclass(frozen=True)
class DashStream:
    initialization: str = field(repr=False)
    media_template: str = field(repr=False)
    start: int
    count: int
    timeline: tuple = ()
    initial: DashInitialization = field(default_factory=DashInitialization, compare=False, repr=False)
    representation: str = ""
    timescale: int | None = None
    starts: tuple = ()


def _media_expiry(uri):
    """Never extend a URL lifetime. Unknown signing schemes are single-use."""
    urls = (uri.initialization, uri.media_template) if isinstance(uri, DashStream) else (uri,)
    deadlines = []
    for url in urls:
        if not url or not provider_url(url):
            return None
        # Direct Expires and Akamai token fields (including encoded separators).
        values = re.findall(r'(?:^|[&~=])(?:expires|exp)=([^&~]*)', unquote(urlsplit(url).query), re.I)
        for value in values:
            if re.fullmatch('[0-9]{1,10}', value):
                if int(value) <= time.time():
                    raise ValueError('TIDAL media URL expired')
                deadlines.append(int(value))
            else:
                deadlines.append(None)
        if not values:
            deadlines.append(None)
    return min(deadlines) if None not in deadlines else None


def _missing_dash_expiry(dash):
    # Both DASH URLs must omit expiry. Reject partial, blank and malformed fields.
    return all(not re.search(r'(?:^|[&~=;])\s*(?:expires|exp)\s*(?=[=&~;]|$)', unquote(urlsplit(url).query), re.I)
               for url in (dash.initialization, dash.media_template))


@dataclass(frozen=True, repr=False)
class ResolutionScope:
    generation: object
    account: str
    market: str
    quality: str
    representation: int
    credential: bytes

    @classmethod
    def capture(cls, backend):
        session = getattr(backend, 'session', None)
        token = getattr(backend, '_dash_access_token', lambda _: None)(session)
        return cls(getattr(backend, '_playback_generation', None),
                   str(getattr(getattr(session, 'user', None), 'id', '') or '').strip(),
                   str(getattr(session, 'country_code', '') or '').strip().upper(),
                   str(backend.quality), SOURCE_REPRESENTATION_VERSION,
                   sha256(str(token).encode()).digest() if token else b'')

    def shareable(self):
        return bool(self.generation and self.credential and self.account and re.fullmatch('[A-Z]{2}', self.market))

    def accepts_refresh(self, issued):
        # The catalog call itself can renew a token within the same login.
        return self == issued or (bool(issued.credential) and replace(self, credential=issued.credential) == issued)


@dataclass(frozen=True, repr=False)
class SourceGrant:
    scope: ResolutionScope
    expires: int | None
    deadline: float
    evidence: tuple
    revoked: threading.Event = field(default_factory=threading.Event, compare=False)

    def live(self):
        return (not self.revoked.is_set() and self.expires is not None and time.time() < self.expires
                and time.monotonic() < self.deadline and self.scope.shareable())


def dash_stream(uri):
    parsed = urlsplit(uri)
    path = Path(unquote(parsed.path))
    if (parsed.scheme != 'file' or parsed.netloc or path.parent != Path(tempfile.gettempdir())
            or not re.fullmatch(r'hiresti_[0-9]+\.mpd', path.name)):
        return None

    root = ET.parse(path).getroot()
    representations = root.findall('.//{*}Representation')
    templates = root.findall('.//{*}SegmentTemplate')
    if root.get('type') != 'static' or len(representations) != 1 or len(templates) != 1:
        return None
    rep, template = representations[0], templates[0]
    codec = (rep.get('codecs') or '').strip().lower()
    if codec not in ('flac', 'aac') and not re.fullmatch(
        r'mp4a\.(?:66|67|68|40\.(?:1|2|3|4|5|6|17|19|20|23|29|39|42))', codec
    ):
        return None
    return dash_segment_template(template)


def dash_segment_template(template, representation=''):
    init = template.get('initialization', '')
    media = template.get('media', '')
    timeline = template.findall('./{*}SegmentTimeline/{*}S')
    if not timeline or not provider_url(init) or not provider_url(media) or media.count('$Number$') != 1:
        return None
    if '$' in init or '$' in media.replace('$Number$', ''):
        return None

    start = int(template.get('startNumber', '1'))
    runs = [(int(item.get('d', '0')), int(item.get('r', '0'))) for item in timeline]
    if start < 0 or any(duration <= 0 or repeat < 0 for duration, repeat in runs):
        return None
    count = sum(repeat + 1 for _, repeat in runs)
    if not 0 < count <= 20000:
        return None
    try:
        scale = int(template.get('timescale', ''))
    except ValueError:
        scale = None
    try:
        starts = tuple(int(s.get('t')) if 't' in s.attrib else None for s in timeline)
    except ValueError:
        starts = ()
    return DashStream(init, media, start, count, tuple(runs), representation=representation,
                      timescale=scale, starts=starts)


def _dash_timeline(dash, period, adaptation, rep, template):
    # Segment numbering is independent of S@t. Resolve the nearest value
    # before deciding whether the first timeline tick needs to be inferred.
    number = '1'
    levels = []
    for node in (period, adaptation, rep):
        templates = node.findall('./{*}SegmentTemplate')
        if len(templates) > 1:
            return replace(dash, starts=())  # ambiguous for the Rust transport
        if templates:
            number = templates[0].get('startNumber', number)
        levels.append((node, templates))
    if not re.fullmatch('[0-9]+', number):
        return replace(dash, starts=())
    dash = replace(dash, start=int(number))

    # Only select_dash has established a static single-period MPD. As in
    # Media3 parseSegmentTimeline, the first omitted S@t starts at tick 0.
    # Keep incomplete or ambiguous metadata unusable by the Rust transport.
    if (not dash.starts or dash.starts[0] is not None or not dash.representation.strip()
            or not re.fullmatch(r'PT(?:0+H)?(?:0+M)?0+(?:\.0+)?S', period.get('start', 'PT0S'))
            or not re.fullmatch('[0-9]+', template.get('timescale', '')) or not dash.timescale):
        return dash
    for node, templates in levels:
        if node.find('./{*}SegmentBase') is not None or node.find('./{*}SegmentList') is not None:
            return dash
        for item in (node, *templates):
            if (not re.fullmatch('0+', item.get('presentationTimeOffset', '0'))
                    or not re.fullmatch(r'0+(?:\.0+)?', item.get('availabilityTimeOffset', '0'))):
                return dash
    timelines = template.findall('./{*}SegmentTimeline')
    if len(timelines) != 1 or len(timelines[0]) != len(dash.starts):
        return dash
    if any(not re.fullmatch('[0-9]+', s.get(key, '0')) for s in timelines[0] for key in ('t', 'd', 'r')):
        return dash
    return replace(dash, starts=(0, *dash.starts[1:]))


def select_dash(payload, formats):
    """Select at most one playable representation per supported codec."""
    try:
        root = ET.fromstring(payload)
        periods = root.findall('./{*}Period')
        if (root.tag.rsplit('}', 1)[-1] != 'MPD' or root.get('type') != 'static'
                or len(periods) != 1 or root.find('.//{*}ContentProtection') is not None):
            raise ValueError
        offers = {}
        for adaptation in periods[0].findall('./{*}AdaptationSet'):
            for rep in adaptation.findall('./{*}Representation'):
                codec = (rep.get('codecs') or adaptation.get('codecs', '')).lower()
                rate = rep.get('audioSamplingRate') or adaptation.get('audioSamplingRate') or 0
                depth = 0
                if codec == 'flac' and ('FLAC' in formats or 'FLAC_HIRES' in formats):
                    codec = 'FLAC'
                    rate = int(rate)
                    declared = re.fullmatch(r'FLAC(?:_HIRES)?,([0-9]+),(16|24)', rep.get('id', ''))
                    if declared:
                        declared_rate, declared_depth = map(int, declared.groups())
                        if rate not in (0, declared_rate):
                            continue
                        rate, depth = declared_rate, declared_depth
                    if 'FLAC_HIRES' not in formats and (rate > 48000 or depth > 16):
                        continue
                elif codec == 'mp4a.40.2' and 'AACLC' in formats:
                    codec, rate = 'AAC', int(rate)
                else:
                    continue
                bandwidth = int(rep.get('bandwidth') or 0)
                template = rep.find('./{*}SegmentTemplate')
                if template is None:
                    template = adaptation.find('./{*}SegmentTemplate')
                dash = dash_segment_template(template, rep.get('id', '')) if template is not None else None
                if dash:
                    dash = _dash_timeline(dash, periods[0], adaptation, rep, template)
                quality = (rate, depth, bandwidth)
                if dash and (codec not in offers or quality > offers[codec][0]):
                    offers[codec] = (quality, dash)
        if offers:
            return {codec: (dash, rate, depth) for codec, ((rate, depth, _), dash) in offers.items()}
    except (ET.ParseError, ValueError):
        pass
    raise ValueError('Unsupported TIDAL DASH manifest')


def read_body(response, current, limit, output, timeout_seconds=None):
    expected = response.headers.get('Content-Length')
    size = 0
    deadline = time.monotonic() + timeout_seconds if timeout_seconds else None
    while True:
        check_current(current)
        if deadline is not None and time.monotonic() > deadline:
            raise TimeoutError('TIDAL transfer exceeded its time limit')
        block = response.read(64 * 1024)
        if not block:
            break
        size += len(block)
        if size > limit:
            raise ValueError('TIDAL audio exceeds the memory limit')
        output(block)
    if not size or (expected is not None and size != int(expected)):
        raise OSError('Incomplete TIDAL response')
    return size


def read_part(url, current, limit=None, attempts=3):
    if limit is None:
        limit = MAX_PART_BYTES
    for attempt in range(attempts):
        check_current(current)
        _media_expiry(url)
        try:
            with urlopen(Request(url), timeout=8) as response:
                if response.status != 200 or not provider_url(response.geturl()):
                    raise ValueError('Unexpected TIDAL fragment response')
                content_length = response.headers.get('Content-Length')
                expected = int(content_length) if content_length is not None else None
                if expected is not None and expected > limit:
                    if expected > MAX_PART_BYTES:
                        raise ValueError('TIDAL audio exceeds the fragment limit')
                    raise AudioCapacityError('TIDAL fragment exceeds its reserved RAM', expected)
                if expected is not None and expected <= 0:
                    raise OSError('Incomplete TIDAL fragment')
                # Read into a bounded allocation instead of growing a bytearray
                # while an extra response chunk is still live.
                check_current(current)
                data = memoryview(bytearray(expected if expected is not None else limit))
                try:
                    received = 0
                    deadline = time.monotonic() + 150
                    while received < len(data):
                        check_current(current)
                        if time.monotonic() > deadline:
                            raise TimeoutError('TIDAL transfer exceeded its time limit')
                        count = response.readinto(data[received:received + 64 * 1024])
                        if not count:
                            break
                        received += count
                    if not received or (expected is not None and received != expected):
                        raise ConnectionError('Incomplete TIDAL fragment')
                    check_current(current)
                    if expected is None and received == limit and response.readinto(data[:1]):
                        if limit == MAX_PART_BYTES:
                            raise ValueError('TIDAL audio exceeds the fragment limit')
                        raise AudioCapacityError('TIDAL fragment exceeds its reserved RAM', limit + 1)
                    return data[:received]
                finally:
                    data.release()
        except HTTPError as error:
            if error.code not in (408, 429, 500, 502, 503, 504) or attempt + 1 == attempts:
                raise OSError(f'TIDAL fragment HTTP {error.code}') from None
        except (URLError, OSError, http.client.HTTPException) as error:
            if attempt + 1 == attempts:
                failure = ConnectionError if is_network_interruption(error) else OSError
                raise failure(f'TIDAL fragment transfer failed ({type(error).__name__})') from None


@dataclass(frozen=True)
class PreparedPcm:
    source_rate: int
    rate: int
    channels: int
    frames: int
    sample_format: str = 'S32LE'
    source_bit_depth: int | None = None
    source_codec: str | None = None
    source_bitrate_bps: int | None = None

    @property
    def frame_bytes(self):
        return self.channels * PREPARED_SAMPLE_BYTES[self.sample_format]

    @property
    def effective_bit_depth(self):
        if self.source_bit_depth is None or (self.rate != self.source_rate and self.source_bit_depth != 24):
            return None
        return min(self.source_bit_depth, 8 * PREPARED_SAMPLE_BYTES[self.sample_format])

    @property
    def bits_lost(self):
        if self.source_bit_depth is None:
            return None
        return max(0, self.source_bit_depth - 8 * PREPARED_SAMPLE_BYTES[self.sample_format])


@dataclass
class Recording:
    fd: int
    from_disk: bool = False
    disk_fd: bool = False
    pcm: PreparedPcm | None = None
    temporary_path: Path | None = None
    disk_identity: tuple[int, int] | None = None
    staging_lock_fd: int | None = None
    session_proof: tuple | None = field(default=None, compare=False, repr=False)

    @property
    def uri(self):
        return f'file:///proc/self/fd/{self.fd}'

    def unlink_staging(self):
        if self.temporary_path is None:
            return
        try:
            directory_fd = os.open(self.temporary_path.parent, os.O_RDONLY | os.O_DIRECTORY)
        except FileNotFoundError:
            self.temporary_path = None
            return
        try:
            fcntl.flock(directory_fd, fcntl.LOCK_EX)
            self.temporary_path.unlink(missing_ok=True)
            self.temporary_path = None
        finally:
            os.close(directory_fd)

    def close(self):
        try:
            self.unlink_staging()
        finally:
            if self.staging_lock_fd is not None:
                os.close(self.staging_lock_fd)
            os.close(self.fd)


@dataclass
class PartialDownload:
    encoded: Recording
    identity: tuple = ()
    fragments: int = 0
    etag: str = ''
    total: int = 0
    resume_scope: tuple | None = field(default=(), repr=False)


@dataclass(frozen=True, repr=False)
class _DiskRead:
    """A single accepted FULL selection, with no authority to fetch media."""
    session: object
    key: str
    consumed: threading.Lock = field(default_factory=threading.Lock)


@dataclass(frozen=True)
class ResolvedAudio:
    selection: tuple
    track: object
    uri: str | DashStream | None
    bit_depth: int
    sample_rate: int
    account_id: str = ''
    pcm: PreparedPcm | None = None
    codec: str | None = None
    require_codec: bool = False
    full_dash_flac: bool = False
    allow_persistent_cache: bool = True
    grant: SourceGrant | None = field(default=None, compare=False, repr=False)
    disk_read: _DiskRead | None = field(default=None, compare=False, repr=False)
    aac_once: object | None = field(default=None, compare=False, repr=False)

    def authorized(self, backend):
        return self.grant is None or (backend is not None and self.grant.scope == ResolutionScope.capture(backend))

    def authorized_for_replay(self, backend, renewal):
        # A peer comparison can revoke the shared grant without changing the
        # login. Completed audio still outlives its transport URL.
        return ((renewal is None or self.grant is None or not self.grant.revoked.is_set())
                and self.authorized(backend))

    def guarded(self, backend, current):
        return lambda: current() and self.authorized(backend)

    def cache_key(self):
        if not self.allow_persistent_cache or not self.account_id or not (self.uri or self.disk_read):
            return None
        if self.full_dash_flac and (self.bit_depth not in (16, 24) or self.sample_rate not in PREPARED_RATES):
            return None
        fields = ('tidal-full-flac', self.selection, self.bit_depth, self.sample_rate)
        return sha256(json.dumps(fields).encode()).hexdigest()

    def matches_flac(self, fd):
        shape = flac_shape(fd)
        if shape:
            return shape[:2] == (self.sample_rate, 2) and shape[-1] == self.bit_depth
        return mp4_flac_bit_depth(fd, self.sample_rate, 2) == self.bit_depth


def copy_audio(source_fd, target_fd, size, current):
    offset = 0
    while offset < size:
        check_current(current)
        written = os.sendfile(target_fd, source_fd, offset, min(size - offset, 4 * 1024**2))
        if not written:
            raise OSError('incomplete TIDAL audio copy')
        offset += written


class EncodedDiskCache:
    """Store complete original audio; the size in the name detects truncated entries."""
    def __init__(self, directory, limit=8 * 1024**3, reserve=8 * 1024**3):
        self.directory = Path(directory)
        self.limit, self.reserve = limit, reserve
        self.entries = {}
        self._entry_stamps = {}
        self._oldest = []
        self._used = 0
        self._directory_stamp = None
        self._quota_key = os.urandom(32)
        self._quota_revision = 0
        try:
            with self._locked_directory(fcntl.LOCK_SH) as directory_fd:
                self._index(os.fstat(directory_fd))
        except FileNotFoundError:
            pass
        except OSError as error:
            LOG.warning('Could not index TIDAL disk cache: %s', error)

    def _files(self):
        return [p for p in self.directory.glob('*.audio')
                if re.fullmatch(r'[0-9a-f]{64}\.[1-9][0-9]{0,11}\.audio', p.name)]

    @contextmanager
    def _locked_directory(self, mode):
        fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, mode)
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _stamp(stat):
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

    def _publish_change(self, directory_fd, previous):
        stat = os.fstat(directory_fd)
        # Two locked mutations may land in the same filesystem clock tick.
        if stat.st_mtime_ns <= previous.st_mtime_ns:
            os.utime(directory_fd, ns=(stat.st_atime_ns, previous.st_mtime_ns + 1))
            stat = os.fstat(directory_fd)
        return self._stamp(stat)

    def _index(self, directory_stat):
        oldest = []
        stamps = {}
        for path in self._files():
            try:
                stat = path.lstat()
            except FileNotFoundError:
                continue
            if S_ISREG(stat.st_mode):
                oldest.append((stat.st_mtime_ns, path, stat.st_size))
                stamps[path] = self._stamp(stat)
        newest = {}
        for mtime, path, _ in oldest:
            key = path.name.split('.')[0]
            if key not in newest or (mtime, path) > newest[key]:
                newest[key] = (mtime, path)
        self.entries = {key: path for key, (_, path) in newest.items()}
        self._entry_stamps = {key: stamps[path] for key, path in self.entries.items()}
        self._used = sum(size for _, _, size in oldest)
        heapq.heapify(oldest)
        self._oldest = oldest
        self._directory_stamp = self._stamp(directory_stat)

    def contains(self, source):
        return source.cache_key() in self.entries

    def evidence(self, source):
        """Use RAM metadata only here. Recheck the open file in the I/O window."""
        key = source.cache_key()
        return self.entries.get(key), self._entry_stamps.get(key)

    def has_complete_file(self, source):
        path = self.entries.get(source.cache_key())
        try:
            return path is not None and path.stat().st_size == int(path.name.split('.')[1])
        except OSError:
            return False

    def discard(self, source, *, expected_identity=None):
        try:
            with self._locked_directory(fcntl.LOCK_EX) as directory_fd:
                previous = os.fstat(directory_fd)
                key = source.cache_key()
                path = self.entries.get(key)
                if path is None:
                    return
                stat = path.stat()
                if expected_identity is not None and (stat.st_dev, stat.st_ino) != expected_identity:
                    return
                path.unlink()
                self.entries.pop(key, None)
                self._entry_stamps.pop(key, None)
                # Remove the known entry from the existing index. External changes
                # still use the usual stamp check on the next cache access.
                index_was_current = self._directory_stamp == self._stamp(previous)
                self._directory_stamp = None
                if index_was_current:
                    self._oldest = [entry for entry in self._oldest if entry[1] != path]
                    heapq.heapify(self._oldest)
                    self._used -= stat.st_size
                stamp = self._publish_change(directory_fd, previous)
                if index_was_current:
                    self._directory_stamp = stamp
        except FileNotFoundError:
            return
        except OSError as error:
            LOG.warning('Could not remove TIDAL cache entry: %s', error)

    def load_into_ram(self, source, current, *, prefetch_limit=None, direct=False, selected=False,
                      expected_identity=None, seal=False):
        path = None
        key = source.cache_key()
        if key is None:
            return None
        speculative = prefetch_limit is not None and not selected
        try:
            with self._locked_directory(fcntl.LOCK_SH) as lock:
                self._refresh_index(lock)
                path = self.entries.get(key)
                if path is None:
                    return None
                flags = os.O_RDONLY | os.O_NOATIME if speculative else os.O_RDONLY
                file = os.fdopen(os.open(path, flags), 'rb')
                try:
                    fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BaseException:
                    file.close()
                    raise
        except (FileNotFoundError, BlockingIOError):
            return None
        except OSError as error:
            LOG.info('Ignoring unreadable TIDAL cache entry: %s', error)
            if path is not None and not source.full_dash_flac and not speculative and expected_identity is None:
                self.discard(source)
            return None
        with file:
            stat = os.fstat(file.fileno())
            if source.grant and source.grant.evidence != (path, self._stamp(stat)):
                # This grant did not observe the replacement object.
                self._entry_stamps[key] = self._stamp(stat)
                return None
            disk_identity = (stat.st_dev, stat.st_ino)
            if expected_identity is not None and disk_identity != expected_identity:
                return None
            size = stat.st_size
            if size <= 0 or size != int(path.name.split('.')[1]):
                if not speculative and expected_identity is None:
                    self.discard(source, expected_identity=disk_identity)
                return None
            if source.full_dash_flac and not source.matches_flac(file.fileno()):
                return None
            if direct:
                return Recording(os.dup(file.fileno()), from_disk=True, disk_fd=True, disk_identity=disk_identity)
            if callable(prefetch_limit):
                prefetch_limit(size)
            elif prefetch_limit is not None and size > prefetch_limit:
                return None
            flags = os.MFD_CLOEXEC | (os.MFD_ALLOW_SEALING if seal else 0)
            ram = Recording(os.memfd_create('srova-tidal-encoded', flags),
                            from_disk=True, disk_identity=disk_identity)
            try:
                copy_audio(file.fileno(), ram.fd, size, current)
                check_current(current)
                if seal:
                    fcntl.fcntl(ram.fd, fcntl.F_ADD_SEALS,
                                fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
                    if os.fstat(ram.fd).st_size != size:
                        raise OSError('Incomplete TIDAL RAM cache copy')
                os.lseek(ram.fd, 0, os.SEEK_SET)
            except BaseException:
                ram.close()
                raise
        LOG.info('TIDAL compressed audio staged in RAM: track_id=%s bytes=%d', source.selection[0], size)
        return ram

    def _staging_file(self):
        fd, name = tempfile.mkstemp(prefix='.prepared-', dir=self.directory)
        path = Path(name)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except BaseException:
            os.close(fd)
            path.unlink(missing_ok=True)
            raise
        return fd, path

    def stage(self, *, anonymous=False):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._locked_directory(fcntl.LOCK_EX) as lock:
            previous = self._refresh_index(lock)
            fd, path = self._staging_file()
            audio_fd = fd
            try:
                if anonymous:
                    # Keep only a locked quota marker. The media fd has no name.
                    with tempfile.TemporaryFile(dir=self.directory) as temporary:
                        audio_fd = os.dup(temporary.fileno())
                self._directory_stamp = self._publish_change(lock, previous)
            except BaseException:
                if audio_fd != fd:
                    os.close(audio_fd)
                os.close(fd)
                path.unlink(missing_ok=True)
                raise
        return Recording(audio_fd, disk_fd=True, temporary_path=path,
                         staging_lock_fd=fd if anonymous else None)

    def anonymize_staged_audio(self, recording, current):
        """Remove the audio pathname while keeping its shared quota reservation."""
        path = recording.temporary_path
        if path is None or recording.staging_lock_fd is not None:
            return
        with self._locked_directory(fcntl.LOCK_EX) as lock:
            check_current(current)
            previous = self._refresh_index(lock)
            stored = os.fstat(recording.fd).st_size
            size = self._staged_claim(path, stored)
            fd, marker = self._staging_file()
            try:
                # The sparse marker reports bytes already allocated by the
                # anonymous descriptor. It contains no encoded data.
                os.ftruncate(fd, stored)
                reserved = marker.with_suffix(f'.{size}')
                marker.rename(reserved)
                marker = reserved
                path.unlink()
            except BaseException:
                os.close(fd)
                marker.unlink(missing_ok=True)
                raise
            recording.staging_lock_fd = fd
            recording.temporary_path = marker
            self._directory_stamp = self._publish_change(lock, previous)

    def _refresh_index(self, directory_fd):
        stat = os.fstat(directory_fd)
        if self._directory_stamp != self._stamp(stat):
            self._index(stat)
        return stat

    @staticmethod
    def _staged_claim(path, size):
        suffix = path.suffix.removeprefix('.')
        return max(size, int(suffix)) if suffix.isdecimal() else size

    def allow_staged_bytes(self, recording, size, current=None):
        with self._locked_directory(fcntl.LOCK_EX) as lock:
            previous = self._refresh_index(lock)
            path = recording.temporary_path
            stored = os.fstat(recording.fd).st_size
            if recording.staging_lock_fd is not None:
                os.ftruncate(recording.staging_lock_fd, stored)
            if path.suffix.removeprefix('.').isdecimal() and size <= self._staged_claim(path, stored):
                # A lower live limit governs new reservations, not already promised bytes.
                if current is not None:
                    check_current(current)
                return
            size = max(size, self._staged_claim(path, stored))
            self._directory_stamp = None
            try:
                if not self._make_room(size, path, stored, current):
                    raise AudioCapacityError('Insufficient TIDAL temporary disk space', size)
                # Advertise promised bytes before releasing the shared directory lock.
                reserved = path.with_suffix(f'.{size}')
                if reserved != path:
                    path.rename(reserved)
                    recording.temporary_path = reserved
            finally:
                self._directory_stamp = self._publish_change(lock, previous)

    @staticmethod
    def _lock_unused(path, stack):
        try:
            file = path.open('rb')
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            file.close()
            return False
        except BaseException:
            file.close()
            raise
        stack.enter_context(file)
        return True

    def _partial_entries(self, staged=None):
        partials = []
        for path in (*self.directory.glob('.prepared-*'), self.directory / '.incoming'):
            if path == staged:
                continue
            try:
                stat = path.lstat()
            except FileNotFoundError:
                continue
            if S_ISREG(stat.st_mode):
                partials.append((path, self._staged_claim(path, stat.st_size), stat))
        return partials

    def _make_room(self, size, staged, stored, current):
        partials = [(path, claim, stat.st_size) for path, claim, stat in self._partial_entries(staged)]
        pending = sum(claim - written for _, claim, written in partials)
        partial_bytes = sum(claim for _, claim, _ in partials)
        needed = max(self._used + partial_bytes + size - self.limit,
                     self.reserve + size - stored + pending - shutil.disk_usage(self.directory).free)
        if needed <= 0:
            return True
        if needed > partial_bytes + self._used:
            return False
        # Plan the entire eviction before deleting files. A pinned reader can
        # make an otherwise plausible reservation impossible.
        partial_victims, complete_victims, deferred = [], [], []
        with ExitStack() as pins:
            try:
                for path, claim, _ in partials:
                    if needed <= 0:
                        break
                    if claim and self._lock_unused(path, pins):
                        partial_victims.append(path)
                        needed -= claim
                while needed > 0 and self._oldest:
                    mtime, path, stored_size = heapq.heappop(self._oldest)
                    stat = path.stat()
                    if mtime != stat.st_mtime_ns:
                        # A replay can move this candidate later without a directory change.
                        heapq.heappush(self._oldest, (stat.st_mtime_ns, path, stored_size))
                    elif self._lock_unused(path, pins):
                        complete_victims.append((mtime, path, stored_size))
                        needed -= stored_size
                    else:
                        deferred.append((mtime, path, stored_size))
                if needed > 0:
                    return False
                if current is not None:
                    check_current(current)
                for path in partial_victims:
                    path.unlink(missing_ok=True)
                for _, path, stored_size in complete_victims:
                    path.unlink()
                    key_to_remove = path.name.split('.')[0]
                    if self.entries.get(key_to_remove) == path:
                        del self.entries[key_to_remove]
                        self._entry_stamps.pop(key_to_remove, None)
                    self._used -= stored_size
                return True
            finally:
                for item in deferred + complete_victims:
                    if item[1].exists():
                        heapq.heappush(self._oldest, item)

    def quota_used_bytes(self):
        try:
            with self._locked_directory(fcntl.LOCK_EX) as lock:
                self._refresh_index(lock)
                return self._used + sum(claim for _, claim, _ in self._partial_entries())
        except FileNotFoundError:
            return 0

    @staticmethod
    def _entry_identity(stat):
        return (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _plan_limit(self, limit, context, lock, pins):
        complete = []
        partials = []
        if lock is not None:
            self._refresh_index(lock)
            partials = self._partial_entries()
            for _, path, _ in self._oldest:
                try:
                    stat = path.lstat()
                except FileNotFoundError:
                    continue
                if S_ISREG(stat.st_mode):
                    complete.append((path, stat.st_size, stat))
            complete.sort(key=lambda item: (item[2].st_mtime_ns, item[0]))

        entries = [('partial', *entry) for entry in partials]
        entries.extend(('complete', *entry) for entry in complete)
        used = sum(claim for _, _, claim, _ in entries)
        remaining = used
        victims = []
        if limit < self.limit:
            for kind, path, claim, stat in entries:
                if remaining <= limit:
                    break
                if claim and self._lock_unused(path, pins):
                    victims.append((kind, path, claim, stat))
                    remaining -= claim

        # Active transfers may write bytes within their claim without changing this plan.
        inventory = [(kind, path.name, stat.st_dev, stat.st_ino, claim,
                      stat.st_mtime_ns if kind == 'complete' else None) for kind, path, claim, stat in entries]
        selected = [(path.name, self._entry_identity(stat)) for _, path, _, stat in victims]
        signed = json.dumps((self._quota_revision, self.limit, limit, context, inventory, selected)).encode()
        return {
            'disk_used_bytes': used,
            'estimated_freed_bytes': sum(stat.st_size for _, _, _, stat in victims),
            'estimated_remaining_bytes': remaining,
            'requires_confirmation': bool(victims),
            'preview_token': hmac.new(self._quota_key, signed, sha256).hexdigest(),
        }, victims

    def preview_limit(self, limit, context):
        with ExitStack() as locks:
            try:
                lock = locks.enter_context(self._locked_directory(fcntl.LOCK_EX))
            except FileNotFoundError:
                lock = None
            return self._plan_limit(limit, context, lock, locks)[0]

    def apply_limit(self, limit, context, preview_token, persist):
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._locked_directory(fcntl.LOCK_EX) as lock, ExitStack() as pins:
            preview, victims = self._plan_limit(limit, context, lock, pins)
            before = os.fstat(lock)
            if preview_token is not None:
                if (not isinstance(preview_token, str) or not preview_token.isascii()
                        or not hmac.compare_digest(preview_token, preview['preview_token'])):
                    raise StorageLimitConflict('stale_preview')
            elif victims:
                raise StorageLimitConflict('confirmation_required')
            if not persist():
                raise OSError('Could not save TIDAL storage settings')

            self.limit = limit
            self._quota_revision += 1
            freed = deleted = 0
            remaining = preview['disk_used_bytes']
            failures = []
            for kind, path, claim, stat in victims:
                try:
                    if self._entry_identity(path.lstat()) != self._entry_identity(stat):
                        failures.append({'kind': kind, 'reason': 'file_changed'})
                        continue
                    path.unlink()
                except OSError as error:
                    LOG.warning('Could not remove TIDAL cache file %s: %s', path.name, error)
                    failures.append({'kind': kind, 'reason': 'delete_failed'})
                    continue
                freed += stat.st_size
                deleted += 1
                remaining -= claim

            if deleted:
                try:
                    self._publish_change(lock, before)
                    os.fsync(lock)
                except OSError as error:
                    LOG.warning('Could not flush TIDAL cache directory: %s', error)
                    failures.append({'kind': 'directory', 'reason': 'flush_failed'})
            try:
                self._index(os.fstat(lock))
                remaining = self._used + sum(claim for _, claim, _ in self._partial_entries())
            except OSError as error:
                self._directory_stamp = None
                LOG.warning('Could not refresh TIDAL cache usage: %s', error)
                failures.append({'kind': 'directory', 'reason': 'usage_refresh_failed'})
            return {'disk_used_bytes': remaining, 'freed_bytes': freed, 'remaining_bytes': remaining,
                    'deleted_count': deleted, 'failures': failures}

    def save(self, source, encoded, current):
        key = source.cache_key()
        if not key:
            return
        size = os.fstat(encoded.fd).st_size
        if not 0 < size <= self.limit:
            return
        if source.full_dash_flac and not encoded.from_disk and not source.matches_flac(encoded.fd):
            return
        try:
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            with self._locked_directory(fcntl.LOCK_EX) as lock:
                check_current(current)
                directory_stat = self._refresh_index(lock)
                cached_path = self.entries.get(key)
                if cached_path is not None:
                    if encoded.from_disk:
                        # A prefetch becomes recent only after successful decode.
                        with cached_path.open('rb') as file:
                            stat = os.fstat(file.fileno())
                            if encoded.disk_identity in (None, (stat.st_dev, stat.st_ino)):
                                os.utime(file.fileno(), None)
                                os.fsync(file.fileno())
                                stamp = self._stamp(os.fstat(file.fileno()))
                                self._entry_stamps[key] = stamp
                                # Only this exact inode and previous stamp can prove our own LRU touch.
                                if (source.grant and source.grant.evidence == (cached_path, self._stamp(stat))
                                        and stamp[-1] == stat.st_size):
                                    return cached_path, stamp
                    return
                if source.full_dash_flac and encoded.from_disk:
                    # The file may have been removed after the read.
                    return
                # Reconcile after an interrupted mutation on the next save.
                self._directory_stamp = None
                try:
                    self._write(key, encoded, size, current, lock)
                finally:
                    stamp = self._publish_change(lock, directory_stat)
                self._directory_stamp = stamp
        except OSError as error:
            LOG.warning('TIDAL disk cache write skipped: %s', error)

    def _write(self, key, encoded, size, current, directory_fd):
        target = self.directory / f'{key}.{size}.audio'
        can_promote = encoded.temporary_path is not None and encoded.staging_lock_fd is None
        temporary = encoded.temporary_path if can_promote else self.directory / '.incoming'
        stored = size if can_promote else 0
        if not self._make_room(size, encoded.temporary_path, stored, current):
            return
        try:
            if can_promote:
                os.fsync(encoded.fd)
            else:
                # An interrupted writer can leave only this unpublished file.
                temporary.unlink(missing_ok=True)
                with temporary.open('xb') as output:
                    copy_audio(encoded.fd, output.fileno(), size, current)
                    os.fsync(output.fileno())
            check_current(current)
            os.replace(temporary, target)
            if can_promote:
                fcntl.flock(encoded.fd, fcntl.LOCK_SH)
            os.fsync(directory_fd)
            stat = target.stat()
            heapq.heappush(self._oldest, (stat.st_mtime_ns, target, size))
            self._used += size
            self.entries[key] = target
            self._entry_stamps[key] = self._stamp(stat)
            LOG.info('TIDAL disk cache saved: bytes=%d', size)
        finally:
            temporary.unlink(missing_ok=True)


@dataclass
class PrefetchBudget:
    free: int
    partial_sizes: dict

    def available_for(self, key):
        # Resuming a partial reuses the bytes already charged at the checkpoint.
        return max(0, self.free + self.partial_sizes.get(key, 0))

    def limit_for(self, key):
        available = self.available_for(key)

        def check(size):
            if size > available:
                raise AudioCapacityError('TIDAL prefetch exceeds its planned space', size)
            return available
        return check

    def finish(self, key, retained_size):
        self.free += self.partial_sizes.pop(key, 0) - retained_size


@dataclass
class NextDownload:
    selection: tuple
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    claim: object = None
    source: ResolvedAudio | None = None
    encoded: Recording | None = None
    quiet_plan: object = None

    def transient_offer(self):
        if self.source is None:
            return False
        if self.source.codec is not None:
            return self.source.codec == 'AAC'
        return self.encoded is None or os.pread(self.encoded.fd, 4, 0) != b'fLaC'


@dataclass(frozen=True)
class CachedPrepared:
    session: object
    audio: ResolvedAudio
    recording: Recording
    identity: tuple[int, int] | None


@dataclass(eq=False)
class QuietLookahead:
    backend: object
    session: object
    quality: str
    account: str
    selections: tuple
    sources: dict = field(default_factory=dict)
    budget: PrefetchBudget | None = None
    first_data: object = None
    active: bool = False
    worker: threading.Thread | None = None
    wake: threading.Event = field(default_factory=threading.Event)
    job: NextDownload | None = None
    scope: ResolutionScope | None = field(default=None, repr=False)
    deferred: bool = False


@dataclass
class QuietCacheStage:
    source: ResolvedAudio
    path: Path
    identity: tuple
    validated: bool = False


class _SingleUseReplacement:
    """Private to the resolving caller, never a reusable grant or a flight result."""

    def __reduce_ex__(self, protocol):
        # copy, deepcopy and pickle all use this reconstruction hook.
        raise TypeError('Cannot duplicate a single-use TIDAL replacement')

    def __init__(self, cache, session, source):
        self._cache = cache
        self._session = session
        self._source = source
        self._deadline = time.monotonic() + REPLACEMENT_HANDOFF_SECONDS
        self._promotion = None
        self.owner = None

    @property
    def source(self):
        return self._source

    def can_bind(self, cache, track_id):
        return self.owner is None and self._cache is cache and self.source.selection[0] == str(track_id)

    def valid(self, cache, backend, selection):
        source = self.source
        return (source is not None and self._cache is cache and self._session is backend.session and cache.ram_daily
                and time.monotonic() < self._deadline and source.selection == selection
                and getattr(source.track, 'allow_streaming', None) is not False
                and source.grant.scope.shareable() and cache._grant_matches(backend, source, self._promotion))

    def note_promotion(self, staged_source, evidence, stamp):
        # Only a validated rename of our open staging inode can supersede
        # a miss. Keep the original grant and its single-use deadline intact.
        source = self.source
        if (source and self._promotion is None and source.grant.evidence == (None, None)
                and source.cache_key() == staged_source.cache_key()
                and source.account_id == staged_source.account_id
                and evidence[0] is not None and evidence[1] == stamp):
            self._promotion = evidence

    def take(self, cache, backend, selection):
        if not self.valid(cache, backend, selection):
            raise Cancelled('TIDAL replacement expired or changed')
        source, self._source = self._source, None
        return source


@dataclass
class Preparation:
    index: int
    track_id: str
    defer_queue_index: bool
    autoplay: bool = True
    token: int | None = None
    parked: tuple | None = None
    resume_position: float = 0.0
    capacity_error: bool = False
    shortfall: int = 0
    retired_output: bool = False
    skipped_track_ids: frozenset | None = None
    network_retry: object = None
    network_wait_generation: int | None = None
    transport_id: str = field(default_factory=lambda: uuid4().hex)
    cached_prepared: CachedPrepared | None = None
    parked_prepared: CachedPrepared | None = None
    parked_reselected: bool = False
    replacement: _SingleUseReplacement | None = field(default=None, init=False, repr=False, compare=False)


@dataclass(frozen=True)
class ParkedSelectionCommit:
    index: int
    transport_id: str
    session: object
    committed_at: float


def prepared_rates(source_rate):
    if source_rate in (176400, 192000):
        return source_rate, source_rate // 2, source_rate // 4
    if source_rate in (88200, 96000):
        return source_rate, source_rate // 2
    return (source_rate,)


def prepared_size(source_rate, rate, channels, frames, sample_format='S32LE'):
    target_frames = (frames * rate + source_rate - 1) // source_rate
    size = target_frames * channels * PREPARED_SAMPLE_BYTES[sample_format]
    if not 0 < size <= sys.maxsize:
        raise ValueError('Invalid TIDAL prepared PCM length')
    return size


def plan_prepared_pcm(source_rate, channels, frames, encoded_size, budget, workspace,
                      *, staged=False, allow_disk=True, source_bit_depth=None, allow_s16=False):
    choices = [(rate, 'S32LE') for rate in prepared_rates(source_rate)]
    if source_bit_depth == 16 and allow_s16:
        choices.insert(1, (source_rate, 'S16LE'))
    elif source_bit_depth == 24 and allow_s16:
        # Prefer the first in-family rate reduction at 24 bits before reducing depth.
        choices.insert(2, (source_rate, 'S16LE'))
    sizes = [prepared_size(source_rate, rate, channels, frames, fmt) for rate, fmt in choices]
    for (rate, fmt), size in zip(choices, sizes):
        if not staged and size + workspace + encoded_size <= budget:
            return rate, False, fmt
        if (staged or allow_disk) and size + workspace <= budget:
            return rate, True, fmt
    minimum = min(sizes) + workspace + (0 if staged or allow_disk else encoded_size)
    raise AudioCapacityError('TIDAL PCM exceeds the available audio RAM', minimum, minimum - budget)


def _flac_streaminfo(header):
    if len(header) != 42 or header[:4] != b'fLaC' or header[4] & 127 or header[5:8] != b'\x00\x00\x22':
        return None
    packed = int.from_bytes(header[18:26], 'big')
    rate, channels, frames = packed >> 44, ((packed >> 41) & 7) + 1, packed & ((1 << 36) - 1)
    source_bit_depth = ((packed >> 36) & 31) + 1
    return rate, channels, frames, True, source_bit_depth


def flac_shape(fd):
    return _flac_streaminfo(os.pread(fd, 42, 0))


def _first_caps_structure(caps):
    # Gst's Python override returns a real structure from indexing. Bare GI
    # lacks indexing and exposes the structure through the introspected method.
    try:
        return caps[0]
    except TypeError:
        return caps.get_structure(0)


def flac_caps_bit_depth(caps, rate, channels):
    if caps is None or caps.get_size() != 1:
        return None
    structure = _first_caps_structure(caps)
    if structure.get_name() != 'audio/x-flac' or not structure.has_field('streamheader'):
        return None
    try:
        headers = structure.get_value('streamheader')
    except TypeError:
        return None
    if not headers or not hasattr(headers[0], 'extract_dup'):
        return None
    first = headers[0]
    header = first.extract_dup(0, min(first.get_size(), 51))
    # qtdemux and flacparse expose the FLAC STREAMINFO using the Ogg mapping.
    if header.startswith(b'\x7fFLAC\x01\x00'):
        header = header[9:]
    shape = _flac_streaminfo(header[:42])
    if shape and shape[:2] == (rate, channels):
        return shape[-1]
    return None


def _mp4_boxes(data, start, end):
    while start + 8 <= end:
        size = int.from_bytes(data[start:start + 4], 'big')
        box_type = data[start + 4:start + 8]
        header = 8
        if size == 1 and start + 16 <= end:
            size = int.from_bytes(data[start + 8:start + 16], 'big')
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield box_type, start + header, start + size
        start += size


def mp4_flac_bit_depth(encoded_fd, rate, channels):
    """Read FLAC STREAMINFO from the fMP4 initialization metadata."""
    data = os.pread(encoded_fd, 128 * 1024, 0)
    if data[4:8] != b'ftyp':
        return None
    contents = [(0, len(data))]
    # stsd has a FullBox header and entry count. fLaC has a version-0
    # AudioSampleEntry header. dfLa is a FullBox followed by FLAC metadata.
    for wanted, skip in ((b'moov', 0), (b'trak', 0), (b'mdia', 0), (b'minf', 0),
                         (b'stbl', 0), (b'stsd', 8), (b'fLaC', 28), (b'dfLa', 4)):
        children = []
        for start, end in contents:
            for box_type, payload, finish in _mp4_boxes(data, start, end):
                if box_type != wanted or payload + skip > finish:
                    continue
                if wanted in (b'stsd', b'dfLa') and data[payload:payload + 4] != bytes(4):
                    continue
                if wanted == b'fLaC' and data[payload + 8:payload + 10] != bytes(2):
                    continue
                children.append((payload + skip, finish))
        contents = children
    depths = set()
    for start, end in contents:
        shape = _flac_streaminfo(b'fLaC' + data[start:min(end, start + 38)])
        if shape and shape[:2] == (rate, channels) and 4 <= shape[-1] <= 32:
            depths.add(shape[-1])
    return depths.pop() if len(depths) == 1 else None


def probe_pcm(encoded_fd, *, include_codec=False):
    import gi
    gi.require_version('Gst', '1.0')
    gi.require_version('GstPbutils', '1.0')
    from gi.repository import Gst, GstPbutils

    Gst.init(None)
    probe = GstPbutils.Discoverer.new(5 * Gst.SECOND)
    info = probe.discover_uri(f'file:///proc/self/fd/{encoded_fd}')
    streams = info.get_audio_streams()
    if len(streams) != 1:
        return None
    stream = streams[0]
    rate = stream.get_sample_rate()
    channels = stream.get_channels()
    duration = info.get_duration()
    frames = 0 if duration == Gst.CLOCK_TIME_NONE else Gst.util_uint64_scale_ceil(duration, rate, Gst.SECOND)
    caps = stream.get_caps()
    entry = _first_caps_structure(caps) if caps and not caps.is_empty() and not caps.is_any() else None
    name = entry.get_name() if entry is not None else None
    depth = flac_caps_bit_depth(caps, rate, channels)
    if depth is None and name == 'audio/x-flac':
        depth = mp4_flac_bit_depth(encoded_fd, rate, channels)
    shape = (rate, channels, frames, False, depth)
    if not include_codec:
        return shape
    codec = None
    if name in ('audio/x-flac', 'audio/x-alac'):
        codec = name.removeprefix('audio/x-').upper()
    elif name == 'audio/mpeg':
        valid, version = entry.get_int('mpegversion')
        if valid and version in (2, 4):
            codec = 'AAC'
    return (*shape, codec)


def decode_to_pcm(encoded_fd, pcm_fd, duration, byte_limit, current, prepared=None, *,
                  sample_format='S32LE', source_bit_depth=None, start_fd=None, source_codec=None):
    import resource
    import signal
    # Bound the child even for a missing duration or a fast decoder between bus messages.
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (byte_limit, byte_limit))
    import gi
    gi.require_version('Gst', '1.0')
    from gi.repository import Gst

    Gst.init(None)
    destination = f'filesink location=/proc/self/fd/{pcm_fd}'
    dither_to_s16 = False
    if prepared:
        source_rate, output_rate, _ = prepared
        dither_to_s16 = sample_format == 'S16LE' and source_bit_depth == 24
        if sample_format == 'S16LE' and source_rate != output_rate:
            raise ValueError('Prepared S16 requires the native source rate')
        if source_rate != output_rate:
            if source_bit_depth == 24:
                # Quantize the resampler output to 24 effective bits, then store its
                # exact S32 representation without a second whole-track allocation.
                destination = ('audioconvert dithering=tpdf dithering-threshold=24 noise-shaping=none ! '
                               'audio/x-raw,format=S24_32LE ! '
                               'audioconvert dithering=none noise-shaping=none ! '
                               f'audio/x-raw,format=S32LE ! {destination}')
            destination = ('audioresample quality=10 ! '
                           f'audio/x-raw,format=S32LE,rate={output_rate},layout=interleaved ! {destination}')
    else:
        destination = f'wavenc ! {destination}'
    dither = 'tpdf dithering-threshold=16' if dither_to_s16 else 'none'
    pipeline = Gst.parse_launch(
        f'filesrc location=/proc/self/fd/{encoded_fd} ! decodebin name=decode '
        f'audioconvert name=converter dithering={dither} noise-shaping=none '
        f'! capsfilter name=pcm_format ! {destination}')
    converter = pipeline.get_by_name('converter')
    caps_filter = pipeline.get_by_name('pcm_format')
    formats = {'S16LE': ('S16LE', 2), 'S24LE': ('S24LE', 3),
               'S24_32LE': ('S24LE', 3), 'S32LE': ('S32LE', 4),
               'F32LE': ('S32LE', 4), 'F64LE': ('S32LE', 4)}
    rejected = []

    def link_pcm(decoder, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        if not caps or caps.is_empty() or caps.is_any():
            return
        spec = caps.to_string().split(';', 1)[0]
        if not spec.startswith('audio/x-raw,'):
            return
        fields = dict(re.findall(r'(\w+)=\((?:string|int)\)([A-Za-z0-9_]+)', spec))
        source_format = fields.get('format')
        if source_format not in formats or not fields.get('rate') or not fields.get('channels'):
            rejected.append(ValueError('TIDAL PCM format is unsupported'))
            return
        rate, channels = int(fields['rate']), int(fields['channels'])
        target, sample_bytes = formats[source_format]
        if prepared and (rate != prepared[0] or channels != prepared[2]):
            rejected.append(ValueError('TIDAL PCM stream changed after format detection'))
            return
        if prepared:
            if source_bit_depth == 24 and source_format not in ('S24LE', 'S24_32LE'):
                rejected.append(ValueError('TIDAL PCM decoder did not produce the expected 24-bit source'))
                return
            if sample_format == 'S16LE' and not dither_to_s16 and source_format != 'S16LE':
                rejected.append(ValueError('Prepared S16 requires verified 24-bit or native 16-bit source samples'))
                return
            target = sample_format
        required = duration * rate * channels * sample_bytes + 44
        if not prepared and duration and required > byte_limit:
            rejected.append(AudioCapacityError('Insufficient space for the negotiated PCM format', required))
            return
        caps_filter.set_property('caps', Gst.Caps.from_string(
            f'audio/x-raw,format={target},rate={rate},channels={channels},layout=interleaved'))
        if pad.link(converter.get_static_pad('sink')) != Gst.PadLinkReturn.OK:
            rejected.append(ValueError('Cannot connect TIDAL PCM decoder'))

    pipeline.get_by_name('decode').connect('pad-added', link_pcm)
    bus = pipeline.get_bus()
    try:
        if start_fd is not None:
            decoders = {'FLAC': ('flacparse', 'flacdec'),
                        'AAC': ('aacparse', 'faad', 'avdec_aac'),
                        'ALAC': ('avdec_alac',)}
            for name in ('typefind', 'qtdemux', *decoders.get(source_codec, ())):
                factory = Gst.ElementFactory.find(name)
                if factory:
                    factory.load()
            print('ready', flush=True)
            if os.read(start_fd, 1) != b'1':
                raise Cancelled()
            os.close(start_fd)
        pipeline.set_state(Gst.State.PLAYING)
        while True:
            check_current(current)
            if rejected:
                raise rejected[0]
            if os.fstat(pcm_fd).st_size > byte_limit:
                raise AudioCapacityError('Decoded TIDAL audio exceeds the memory limit')
            message = bus.timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if not message:
                continue
            if message.type == Gst.MessageType.ERROR:
                if rejected:
                    raise rejected[0]
                error, _ = message.parse_error()
                # Prepared output is bounded by its verified frame count or
                # estimated duration. Reaching it does not prove RAM exhaustion.
                if not prepared and (os.fstat(pcm_fd).st_size >= byte_limit
                                     or error.matches(Gst.ResourceError.quark(), Gst.ResourceError.NO_SPACE_LEFT)):
                    raise AudioCapacityError('Decoded TIDAL audio exceeds the memory limit', byte_limit + 1)
                raise ValueError('TIDAL audio could not be fully decoded to PCM')
            break
    finally:
        pipeline.set_state(Gst.State.NULL)
    size = os.fstat(pcm_fd).st_size
    if prepared:
        if not 0 < size <= byte_limit or size % (prepared[2] * PREPARED_SAMPLE_BYTES[sample_format]):
            raise ValueError('Invalid prepared TIDAL PCM output')
        return size
    header = os.pread(pcm_fd, 12, 0)
    if size <= 44 or size > byte_limit or header[:4] != b'RIFF' or header[8:] != b'WAVE':
        raise ValueError('Incomplete TIDAL PCM output')
    return size


def run_pcm_worker(args, pass_fds, current, *, executable=None, before_decode=None):
    check_current(current)
    command = [str(executable)] if executable is not None else [sys.executable, '-I', __file__]
    command.extend(map(str, args))
    start_fd = release_fd = None
    if before_decode is not None:
        start_fd, release_fd = os.pipe2(os.O_CLOEXEC)
        pass_fds = (*pass_fds, start_fd)
        command.extend(('--start-fd', str(start_fd)))
    try:
        worker = subprocess.Popen(command, pass_fds=pass_fds, stdout=subprocess.PIPE)
    except BaseException:
        if release_fd is not None:
            os.close(release_fd)
        raise
    finally:
        if start_fd is not None:
            os.close(start_fd)
    with worker:
        try:
            if release_fd is not None:
                while not select.select([worker.stdout], [], [], .10)[0]:
                    check_current(current)
                if worker.stdout.readline() != b'ready\n':
                    raise ValueError('TIDAL PCM worker did not warm up')
                check_current(current)
                before_decode()
                os.write(release_fd, b'1')
            while True:
                check_current(current)
                try:
                    result = worker.wait(timeout=.10)
                    break
                except subprocess.TimeoutExpired:
                    continue
        except BaseException:
            if worker.poll() is None:
                worker.terminate()
                try:
                    worker.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()
            raise
        finally:
            if release_fd is not None:
                os.close(release_fd)
        payload = worker.stdout.read()
    if result == 75:
        requested = int(payload or 0)
        raise AudioCapacityError('TIDAL PCM exceeds the available audio RAM', requested or None)
    if result:
        raise ValueError('TIDAL audio could not be fully decoded to PCM')
    return payload


def native_flac_worker(path):
    expected = os.environ.get('SROVA_NATIVE_FLAC_WORKER_SHA256', '')
    if not path.is_absolute() or not re.fullmatch(r'[0-9a-f]{64}', expected):
        return None
    try:
        if not path.is_file() or not os.access(path, os.X_OK):
            return None
        digest = sha256()
        with path.open('rb') as worker:
            for block in iter(lambda: worker.read(128 * 1024), b''):
                digest.update(block)
        if digest.hexdigest() == expected:
            return path
    except OSError:
        pass
    return None


def _session_flac_plan(fd, pcm, exact, limit):
    """Check sealed RAM and bounded metadata independently of the duration probe."""
    from tidal_cache_equivalence import FMP4_INIT_LIMIT, flac_init_identity, full_flac_timeline

    if (pcm.source_codec != 'FLAC' or pcm.sample_format != 'S32LE' or pcm.channels != 2
            or pcm.source_rate != pcm.rate or pcm.rate not in PREPARED_RATES
            or pcm.source_bit_depth not in (16, 24) or os.geteuid() == 0
            or not 0 < (size := os.fstat(fd).st_size) <= AUDIO_RAM_BYTES
            or not os.readlink(f'/proc/self/fd/{fd}').startswith('/memfd:')
            or fcntl.fcntl(fd, fcntl.F_GET_SEALS) & 15 != 15):
        return None
    header = os.pread(fd, 42, 0)
    shape = _flac_streaminfo(header)
    wrapped = shape is None
    if wrapped:
        prefix = os.pread(fd, FMP4_INIT_LIMIT, 0)
        streaminfo = bytearray()
        info = flac_init_identity(prefix, streaminfo=streaminfo)
        if not info or info.channels != 2 or info.shape != (pcm.rate, pcm.source_bit_depth):
            return None
        frames = info.frames
    else:
        if (shape[:2] != (pcm.rate, pcm.channels) or shape[4] != pcm.source_bit_depth
                or not any(header[26:42])):
            return None
        frames = shape[2]
    bound = frames * pcm.frame_bytes
    if not 0 < bound <= min(limit, AUDIO_RAM_BYTES) or (exact and frames != pcm.frames):
        return None
    large = size > 256 << 20 or bound > 512 << 20
    payloads = []
    if wrapped and full_flac_timeline(fd, prefix, info, payloads=payloads):
        # qtdemux/flacparse may discard an entire block, even with an
        # integral duration. Keep the original GST limits and avoid a
        # second whole-file buffer by passing only sealed byte ranges.
        if large or payloads[-1][2] <= 32:
            layout = b'fLaC\x80\x00\x00\x22' + streaminfo + b''.join(
                struct.pack('>II', offset, length) for offset, length, _ in payloads)
            return bound, 1, True, layout
        return bound, 1, bool(frames * 1_000_000_000 % pcm.rate), None
    if large:
        return None
    return bound, int(wrapped), wrapped and full_flac_timeline(fd, prefix, info), None


def _session_flac_decode(fd, output, current, pcm, exact, limit, before_decode):
    """Decline before release only. Never replay a started or partial conversion."""
    child = Path(__file__).with_name('tidal_flac_gst.py')
    try:
        plan = _session_flac_plan(fd, pcm, exact, limit)
        if plan is None or not child.is_file():
            return None
    except OSError:
        check_current(current)
        return None
    bound, wrapped, full_timeline, layout = plan
    released = False

    def release():
        nonlocal released
        released = True
        before_decode()

    args = ['-I', '-B', child, fd, output, bound, pcm.rate, pcm.source_bit_depth, wrapped]
    if full_timeline:
        args.append('--full-timeline')
    index = None
    try:
        fds = (fd, output)
        if layout:
            index = os.memfd_create('flac-ranges', os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
            if os.write(index, layout) != len(layout):
                raise ValueError('Short FLAC range index')
            fcntl.fcntl(index, fcntl.F_ADD_SEALS, 15)
            args.extend(('--ranges', index))
            fds += (index,)
        run_pcm_worker(args, fds, current, executable=sys.executable, before_decode=release)
    except (OSError, ValueError):
        check_current(current)
        if layout or released or os.fstat(output).st_size:
            raise
        LOG.warning('Session FLAC worker unavailable before release, using decodebin')
        return None
    finally:
        if index is not None:
            os.close(index)
    check_current(current)
    if not released or os.fstat(output).st_size != bound:
        raise ValueError('Incomplete session FLAC output')
    LOG.info('TIDAL session FLAC worker complete')
    return bound


def _session_aac_worker(fd, current, *, output=None, pcm=None, limit=None, before_decode=None):
    child = Path(__file__).with_name('tidal_aac_gst.py')
    args = ['-I', '-B', child, fd]
    if output is None:
        result = run_pcm_worker(args, (fd,), current, executable=sys.executable)
        return json.loads(result)
    if (pcm.rate != pcm.source_rate or pcm.channels != 2 or pcm.sample_format != 'S32LE'
            or pcm.source_bit_depth is not None or before_decode is None):
        raise ValueError('Invalid AAC session format')
    args.extend((output, pcm.rate, limit))
    run_pcm_worker(args, (fd, output), current, executable=sys.executable, before_decode=before_decode)
    check_current(current)
    size = os.fstat(output).st_size
    if (not 0 < size <= limit or size % pcm.frame_bytes
            or size // pcm.frame_bytes < pcm.frames - PCM_DURATION_SLACK_SECONDS * pcm.rate):
        raise ValueError('Invalid AAC session output')
    return size


def decode_in_worker(encoded_fd, pcm_fd, duration, current, byte_limit, prepared=None, *,
                     sample_format='S32LE', source_bit_depth=None, before_decode=None, source_codec=None):
    worker_path = os.environ.get('SROVA_NATIVE_FLAC_WORKER')
    if (source_codec in (None, 'FLAC') and before_decode is None and worker_path
            and prepared and sample_format == 'S32LE'
            and source_bit_depth in (16, 24)):
        check_current(current)
        shape = flac_shape(encoded_fd) if S_ISREG(os.fstat(encoded_fd).st_mode) else None
        if shape is not None:
            rate, channels, frames, exact, depth = shape
            expected = frames * 8  # Two S32LE samples per native frame.
            if (exact and rate in PREPARED_RATES and channels == 2 and depth == source_bit_depth
                    and prepared == (rate, rate, channels) and 0 < expected <= byte_limit
                    and (worker := native_flac_worker(Path(worker_path))) is not None):
                try:
                    run_pcm_worker([encoded_fd, pcm_fd, expected, rate, depth, frames],
                                   (encoded_fd, pcm_fd), current, executable=worker)
                    check_current(current)
                    if os.fstat(pcm_fd).st_size != expected:
                        raise ValueError('Native FLAC worker returned an incomplete PCM extent')
                    return expected
                except (AudioCapacityError, OSError, ValueError) as error:
                    check_current(current)
                    os.ftruncate(pcm_fd, 0)
                    os.lseek(pcm_fd, 0, os.SEEK_SET)
                    LOG.warning('Retrying native FLAC via GStreamer: %s', error)
    args = ['--decode-pcm', encoded_fd, pcm_fd, duration, byte_limit]
    if prepared:
        args.extend(('--prepared-pcm', *prepared))
        if sample_format != 'S32LE':
            args.extend(('--prepared-sample-format', sample_format))
        if source_bit_depth is not None:
            args.extend(('--prepared-source-bit-depth', source_bit_depth))
    if before_decode is None:
        run_pcm_worker(args, (encoded_fd, pcm_fd), current)
    else:
        if source_codec is not None:
            args.extend(('--source-codec', source_codec))
        run_pcm_worker(args, (encoded_fd, pcm_fd), current, before_decode=before_decode)
    return os.fstat(pcm_fd).st_size


class MemoryCache:
    def __init__(self, disk_directory=None, *, ram_limit=None):
        self.ram_daily = os.environ.get('SROVA_RAM_DAILY') == '1'
        if disk_directory is None:
            base = Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache')
            disk_directory = os.environ.get('SROVA_TIDAL_AUDIO_CACHE_DIR') or base / 'srova' / 'tidal-audio-v1'
        self._quiet_plan = None
        self._quiet_pending = []
        self._quiet_disk_bytes = 0
        self._quiet_equivalence_dirty = False
        with self._music_cache_window():
            self.disk = EncodedDiskCache(disk_directory)
            if self.ram_daily:
                from tidal_cache_equivalence import TidalCacheEquivalence

                self._quiet_disk_bytes = self.disk.quota_used_bytes()
                self._quiet_equivalence_path = self.disk.directory / '.equivalence-v1.json'
                self._quiet_equivalence = TidalCacheEquivalence.load(self._quiet_equivalence_path)
        self.prepare_direct = None
        self.prepare_direct_format = None
        self.active = None
        self.active_audio = None
        self.active_prepared_generation = None
        self.active_transport_id = None
        self.parked_selection_commit = None
        self.failed_handoff = None
        self.previous = None
        self.previous_audio = None
        self.next_downloads = {}
        self.lookahead = ()
        self.window = set()
        self.partials = {}
        self.prefetch_scheduler = None
        self.prefetch_selector = None
        self.prefetch_queued = False
        self.refresh_targets = False
        self.prefetch_budget = None
        self.prefetch_backend = None
        self.encoded_sizes = {}
        self.ready = {}
        self.session_inputs = {}
        self._session_worker = threading.local()
        self.download_lock = threading.Lock()
        # Native Play can synchronously repeat a parked selection on the
        # same thread while other navigations wait for cursor publication.
        self.navigation_lock = threading.RLock()
        self.resolution_lock = threading.Lock()  # Finish superseded foreground work before a PCM hit starts.
        self._source_lock = threading.Lock()
        self._source_flights = {}
        self._sources = {}
        self.staging_lock = threading.Lock()  # One growing encoded/PCM pair at a time.
        self.disk_io_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.transfers = {}
        self.starting = False
        self.preparation = None
        self.selection_generation = 0
        self.pending_selection = None
        self.failed_track = None
        self.capacity_failed = False
        self.unavailable_notice = None
        self.capacity_notice = None
        self.network_generation = 0
        self._ram_limit = None
        self._pcm_limit = PCM_LIMITS[-1]
        if ram_limit is not None:
            self.set_ram_limit(ram_limit)

    @contextmanager
    def _music_cache_window(self):
        if not self.ram_daily:
            yield
            return
        from tidal_cache_gate import cache_request

        cache_request('open')
        try:
            yield
        finally:
            cache_request('close')

    def quiet_disk_used_bytes(self):
        return self._quiet_disk_bytes

    @contextmanager
    def quiet_cache_mutation(self):
        """The caller must first stop PCM conversion and the physical output."""
        with self.resolution_lock, self.staging_lock, self.disk_io_lock, self._music_cache_window():
            try:
                yield self.disk
            finally:
                self._quiet_disk_bytes = self.disk.quota_used_bytes()

    @property
    def pcm_limit(self):
        return self._pcm_limit

    def set_pcm_limit(self, limit):
        """Apply to the next native PCM preparation without disturbing playback."""
        if type(limit) is not int or limit not in PCM_LIMITS:
            raise ValueError('TIDAL single PCM limit must be 1, 2, 3 or 4 GiB in bytes')
        with self.state_lock:
            self._pcm_limit = limit

    @property
    def ram_limit(self):
        """Return the current total limit in bytes, including any borrowing."""
        return AUDIO_RAM_BYTES if self._ram_limit is None else self._ram_limit

    def set_ram_limit(self, limit):
        """Set the runtime-only limit without invalidating prepared playback."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError('TIDAL audio RAM limit must be a positive byte count')
        with self.state_lock:
            previous = self.ram_limit
            self._ram_limit = limit
            if limit == previous:
                return
            if limit < previous:
                for key, job in list(self.next_downloads.items()):
                    if job.claim is None and not job.finished.is_set():
                        self._retire_next_locked(key)
                if self._quiet_plan:
                    self._quiet_plan.active = False
                    self._quiet_plan.wake.set()
                    self._quiet_plan = None
            self.prefetch_budget = None
        self.request_prefetch()

    def progress(self):
        with self.state_lock:
            entries = [entry for entry in (self.transfers.get(False), self.transfers.get(True)) if entry]
        for transfer, current, background in entries:
            if current():
                return dict(transfer, background=bool(background and background()))
        return None

    def _progress_callback(self, title, current, background=None):
        previous = None
        notify = getattr(getattr(self._session_worker, 'claim', None), 'note_activity', None)

        def progress(stage, done, total):
            nonlocal previous
            with self.state_lock:
                if not current():
                    return
                # A title, total or foreground/background slot cannot identify
                # a transfer. Rewinds invalidate continuity even within one job.
                if previous is None or (stage == 'download' and (
                        previous['stage'] != stage or done < previous['done']
                        or total != previous['total'])):
                    identity = uuid4().hex
                else:
                    identity = previous['transfer_id']
                transfer = {'stage': stage, 'done': done, 'total': total, 'title': title,
                            'transfer_id': identity}
                previous = transfer
                self.transfers[background is not None] = (transfer, current, background)
            if notify and stage == 'download':
                notify(stage, done, total)
        return progress

    @staticmethod
    def _selection(backend, track_id):
        return (str(track_id), str(backend.quality))

    @staticmethod
    def _authenticated_account(session, backend):
        user = getattr(session, 'user', None)
        if user is None or not (getattr(session, 'access_token', None) or getattr(backend, 'user', None) is user):
            return ''
        return str(getattr(user, 'id', '') or '').strip()

    @staticmethod
    def _verified_prepared_identity(audio, recording):
        if audio.pcm is None or recording is None or recording.pcm != audio.pcm or recording.uri != audio.uri:
            return None
        pcm = audio.pcm
        if (pcm.rate not in PREPARED_RATES or pcm.channels != 2 or pcm.frames <= 0
                or pcm.sample_format not in PREPARED_SAMPLE_BYTES):
            return None
        return MemoryCache._sealed_identity(recording, pcm.frames * pcm.frame_bytes)

    @staticmethod
    def _sealed_identity(recording, size=None):
        required = fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL
        try:
            extent = os.fstat(recording.fd)
            if (S_ISREG(extent.st_mode) and extent.st_size > 0 and (size is None or extent.st_size == size)
                    and fcntl.fcntl(recording.fd, fcntl.F_GET_SEALS) & required == required):
                return extent.st_dev, extent.st_ino
        except OSError:
            pass
        return None

    @staticmethod
    def _renewed_recording(backend, audio, recording, identity, renewal):
        proof = recording.session_proof if recording is not None else None
        return (identity is not None and proof is not None and proof[0] is audio and proof[1] == identity
                and renewal is not None and proof[2]() is renewal and renewal.accepts_resident(backend, audio))

    def session_resident_locked(self, backend, audio, encoded, renewal):
        if renewal is None:
            return False
        if encoded is not None:
            if self.session_inputs.get(id(encoded)) is not encoded:
                return False
            recording, identity = encoded, self._sealed_identity(encoded)
        elif audio.pcm is not None:
            recording = self._resident_recording_locked(audio) or self.ready.get(audio.uri)
            identity = self._verified_prepared_identity(audio, recording)
        else:
            return False
        return self._renewed_recording(backend, audio, recording, identity, renewal)

    def select_cached_prepared(self, backend, track_id, *, renewal=None):
        with self.state_lock:
            session = getattr(backend, 'session', None)
            account = self._authenticated_account(session, backend)
            if not account:
                return None
            selection = self._selection(backend, track_id)
            for audio, recording in ((self.active_audio, self.active), (self.previous_audio, self.previous)):
                if audio and audio.selection == selection and audio.account_id == account:
                    identity = self._verified_prepared_identity(audio, recording)
                    if identity is not None and (audio.authorized_for_replay(backend, renewal) or self._renewed_recording(
                            backend, audio, recording, identity, renewal)):
                        return CachedPrepared(session, audio, recording, identity)
        return None

    def replacement_source(self, backend, selection, current):
        if not self.ram_daily:
            return self._shared_source(backend, selection, current)
        issued = []
        source = self._shared_source(backend, selection, current, v2_only=True, on_fresh=issued.append)
        if not issued:
            return source
        if len(issued) != 1 or issued[0].source is not source:
            raise Cancelled('TIDAL replacement source changed')
        return issued[0]

    def replacement_current_locked(self, backend, selection, cached, source):
        """Recheck only RAM state at queue commit. No file access or SDK calls."""
        if cached is None:
            if isinstance(source, _SingleUseReplacement):
                return source.owner is None and source.valid(self, backend, selection)
            return (source is not None and source.selection == selection and source.grant is not None
                    and getattr(source.track, 'allow_streaming', None) is not False
                    and self._source_reusable(backend, source))
        audio = cached.audio
        return (cached.session is backend.session and cached.identity is not None
                and audio.selection == selection and audio.authorized(backend)
                and audio.account_id == self._authenticated_account(cached.session, backend)
                and self._resident_recording_locked(audio) is cached.recording)

    def _resident_recording_locked(self, audio):
        if self.active_audio is audio:
            return self.active
        if self.previous_audio is audio:
            return self.previous
        return None

    def _prepared_request_current_locked(self, backend, request, *, loaded=False):
        proof = request.cached_prepared or request.parked_prepared
        if (self.preparation is not request or proof is None or proof.identity is None or not proof.audio.account_id
                or proof.session is not getattr(backend, 'session', None)
                or not proof.audio.authorized(backend)
                or proof.audio.account_id != self._authenticated_account(proof.session, backend)
                or proof.audio.selection != self._selection(backend, request.track_id)):
            return False
        if loaded:
            present = self.active_audio is proof.audio and self.active is proof.recording
        else:
            present = self._resident_recording_locked(proof.audio) is proof.recording
            if not present and request.parked_prepared:
                present = self.ready.get(proof.audio.uri) is proof.recording
        return present and proof.identity == self._verified_prepared_identity(proof.audio, proof.recording)

    def prepared_request_current(self, backend, request, *, loaded=False):
        with self.state_lock:
            return self._prepared_request_current_locked(backend, request, loaded=loaded)

    def resume_parked_selection(self, backend, request, matches_item, schedule):
        with self.state_lock:
            if not request.parked_prepared or not matches_item():
                return False
            ready = self._prepared_request_current_locked(backend, request)
            if request.parked is None:
                accepted = request.autoplay and (ready or self._prepared_request_current_locked(backend, request, loaded=True))
                if accepted:
                    request.parked_reselected = True
                return accepted
            if self.starting or not ready:
                return False
            start = not request.autoplay
            request.autoplay = True
            request.parked_reselected = True
        if start:
            schedule(self.resume_preparation, request)
        return True

    def record_parked_selection_commit_locked(self, request, index):
        if request.parked_reselected:
            self.parked_selection_commit = ParkedSelectionCommit(
                index, request.transport_id, request.parked_prepared.session, time.monotonic(),
            )

    def recent_parked_selection_transport(self, backend, track_id, index, matches_playing_item, arrived_at):
        # A legacy selection GET carries no gesture ID. Merge only the short
        # burst following a successful parked selection. Repeats never extend it.
        with self.state_lock:
            commit = self.parked_selection_commit
            audio = self.active_audio
            if (commit is None or abs(arrived_at - commit.committed_at) >= PARKED_RESELECTION_WINDOW_SECONDS
                    or self.preparation is not None or self.failed_handoff is not None
                    or self.active_transport_id != commit.transport_id or self.active_prepared_generation is None
                    or index not in (None, commit.index) or audio is None
                    or audio.selection != self._selection(backend, track_id)
                    or commit.session is not getattr(backend, 'session', None)
                    or not audio.account_id or audio.account_id != self._authenticated_account(commit.session, backend)):
                return None
            if matches_playing_item(commit.index, self.active_prepared_generation):
                return commit.transport_id
            return None

    def fail_cached_preparation(self, request):
        with self.state_lock:
            if self.preparation is not request:
                return False
            self._cancel_preparation_locked()
            self.failed_track = request.track_id
            self.capacity_failed = False
            return True

    def _grant_current(self, backend, source):
        return source.grant.live() and self._grant_matches(backend, source)

    def _grant_matches(self, backend, source, promotion=None):
        grant = source.grant
        return (not grant.revoked.is_set() and grant.scope == ResolutionScope.capture(backend)
                and (promotion or grant.evidence) == self.disk.evidence(source)
                and source.account_id == grant.scope.account
                and str(source.track.id) == source.selection[0])

    def _source_reusable(self, backend, source):
        if source.grant is None:
            return not hasattr(backend, '_playback_generation')
        # Bind the exact immutable offer, including URLs, timeline and shape.
        with self._source_lock:
            return (self._sources.get((source.grant.scope, source.selection)) is source
                    and self._grant_current(backend, source))

    def _forget_media(self, uri):
        with self._source_lock:
            for key, source in list(self._sources.items()):
                if source.uri is uri:
                    del self._sources[key]

    def _shared_source(self, backend, selection, current, *, v2_only=False, on_fresh=None, replace_offer=None):
        """One SDK call chain per authenticated source, independent of caller cancellation."""
        session = getattr(backend, 'session', None)
        check_current(current)
        scope = ResolutionScope.capture(backend)

        def check_scope(expected):
            if ResolutionScope.capture(backend) != expected or getattr(backend, 'session', None) is not session:
                raise Cancelled('TIDAL source scope changed before request')

        check_current(current)
        check_scope(scope)
        if v2_only and not scope.shareable():
            raise ForegroundResolutionRequired()
        if scope.generation is None:
            if not hasattr(backend, '_stream_resolution_lock'):
                return self._resolve_source(backend, selection)
            with backend._stream_resolution_lock:
                check_current(current)
                check_scope(scope)
                return self._resolve_source(backend, selection, (session, scope))
        resume = None
        while True:
            key = scope, selection
            with self._source_lock:
                for old, source in list(self._sources.items()):
                    if not self._grant_current(backend, source):
                        del self._sources[old]
                if key in self._sources and self._sources[key] is not replace_offer:
                    return self._sources[key]
                flight = self._source_flights.get(key)
                if flight is None:
                    flight = self._source_flights[key] = SourceFlight()
                    break
                subscriber = object()
                flight.subscribers[subscriber] = current
            try:
                while not flight.done():
                    check_current(current)
                    if not scope.accepts_refresh(ResolutionScope.capture(backend)):
                        raise Cancelled('TIDAL source scope changed')
                    wait([flight], timeout=.05)
            finally:
                with self._source_lock:
                    flight.subscribers.pop(subscriber, None)
            check_current(current)
            try:
                source = flight.result()
            except ForegroundResolutionRequired as deferred:
                if v2_only:
                    raise
                # Only an existing subscriber receives this continuation. Never
                # put a partial offer or failed SDK result in the reusable cache.
                issued = ResolutionScope.capture(backend)
                if not scope.accepts_refresh(issued) or (deferred.scope and deferred.scope != issued):
                    raise Cancelled('TIDAL source scope changed before foreground retry')
                scope = issued
                resume = deferred.resume
                continue
            if not source.authorized(backend):
                raise Cancelled('TIDAL source scope changed')
            if self._source_reusable(backend, source):
                return source
            scope = source.grant.scope
            resume = None

        def needed():
            while True:
                with self._source_lock:
                    if self._source_flights.get(key) is not flight:
                        return False
                    subscribers = flight.subscribers.copy()
                # Guards can acquire application locks. A caller can subscribe
                # while they run, so retirement must recheck membership atomically.
                if current() or any(guard() for guard in subscribers.values()):
                    return True
                with self._source_lock:
                    if self._source_flights.get(key) is not flight:
                        return False
                    if flight.subscribers.keys() != subscribers.keys():
                        continue
                    del self._source_flights[key]
                    return False

        try:
            timing = getattr(current, 'lookup_phase', None)
            if timing:
                started = time.monotonic()
            with backend._stream_resolution_lock:
                if timing:
                    acquired = time.monotonic()
                check_scope(scope)
                check_current(needed)
                check_scope(scope)
                if v2_only:
                    # The catalog SDK can refresh credentials. Serialize it with
                    # quality changes, then let independent v2 HTTP waits overlap.
                    def same_login():
                        return backend.session is session and scope.accepts_refresh(ResolutionScope.capture(backend))

                    track = self._catalog_track(session, selection, same_login)
                elif resume is not None:
                    source = resume()
                else:
                    source = self._resolve_source(backend, selection, (session, scope))
                issued = ResolutionScope.capture(backend)
            if not scope.accepts_refresh(issued):
                raise Cancelled('TIDAL authorization changed during source resolution')
            if v2_only:
                check_current(needed)
                check_scope(issued)
                if timing:
                    catalogued = time.monotonic()
                source = self._resolve_source(backend, selection, (session, issued), preloaded=track,
                                              manifest_needed=needed if on_fresh is not None else None)
                if timing:
                    LOG.info('TIDAL cache lookup phase=%s lock_ms=%d catalog_ms=%d manifest_ms=%d',
                             timing, (acquired - started) * 1000, (catalogued - acquired) * 1000,
                             (time.monotonic() - catalogued) * 1000)
                if issued != ResolutionScope.capture(backend):
                    raise Cancelled('TIDAL authorization changed during speculative manifest')
            grant = SourceGrant(issued, _media_expiry(source.uri), time.monotonic() + SOURCE_REUSE_SECONDS,
                                self.disk.evidence(source))
            source = replace(source, grant=grant)
            if (on_fresh is not None and v2_only and grant.expires is None and source.full_dash_flac
                    and source.codec == 'FLAC' and source.require_codec and isinstance(source.uri, DashStream)
                    and _missing_dash_expiry(source.uri)):
                on_fresh(_SingleUseReplacement(self, session, source))
            with self._source_lock:
                if self._source_flights.get(key) is not flight:
                    raise Cancelled('TIDAL source resolution retired')
                del self._source_flights[key]
                if self._grant_current(backend, source):
                    if len(self._sources) >= MAX_SHARED_SOURCES:
                        del self._sources[next(iter(self._sources))]
                    self._sources[issued, selection] = source
            flight.set_result(source)
        except BaseException as error:
            with self._source_lock:
                if self._source_flights.get(key) is flight:
                    del self._source_flights[key]
            flight.set_exception(error)
        check_current(current)
        source = flight.result()
        if not source.authorized(backend):
            raise Cancelled('TIDAL authorization changed during source resolution')
        return source

    @staticmethod
    def _catalog_track(session, selection, current):
        from backend.tidal import TidalBackend

        try:
            track = session.track(selection[0])
        except Exception as error:
            check_current(current)
            failure = _source_error('catalog', TidalBackend._source_failure_kind(error), selection[0])
            if failure is None:
                raise
            if type(failure) is ConnectionError and is_network_interruption(error):
                raise CatalogNetworkError("TIDAL catalog network request failed") from error
            raise failure from error
        check_current(current)
        if str(track.id) != selection[0]:
            raise ValueError('TIDAL catalog returned a different recording')
        return track

    @staticmethod
    def _session_manifest(get_manifest, track, session, needed, current):
        """Retry just the v2 read, outside the resolution lock and before any media offer."""
        from requests import RequestException
        from time import sleep

        try:
            return get_manifest(track.id, session=session)
        except (RequestException, TimeoutError, ConnectionError) as error:
            response = getattr(error, 'response', None)
            status = getattr(response, 'status_code', None)
            if status is None:
                if not is_network_interruption(error):
                    raise
            elif (status not in (408, 425, 500, 502, 503, 504)
                  or getattr(response, 'headers', {}).get('Retry-After') not in (None, '0', '1')):
                raise
        # The first attempt has released its response. A subscriber can keep
        # a shared flight alive even if the original selection has moved on.
        check_current(needed)
        check_current(current)
        LOG.info('TIDAL DASH manifest retry status=%s', status or 'network')
        sleep(1)
        check_current(needed)
        check_current(current)
        return get_manifest(track.id, session=session)

    @staticmethod
    def _resolve_source(backend, selection, binding=None, *, preloaded=None, manifest_needed=None):
        from backend.tidal import PlaybackCatalogTrack, TidalBackend
        from requests import RequestException

        if preloaded is not None and (binding is None or str(preloaded.id) != selection[0]):
            raise Cancelled('TIDAL speculative catalog result does not match the request')
        with nullcontext() if preloaded is not None else backend._stream_resolution_lock:
            if binding is None:
                session = backend.session
                generation = getattr(backend, '_playback_generation', None)
            else:
                session, validated = binding
                generation = validated.generation
                if validated != ResolutionScope.capture(backend):
                    raise Cancelled('TIDAL authorization changed before source resolution')
            account = MemoryCache._quiet_account(session)
            market = getattr(session, 'country_code', None)

            def current():
                return (backend.session is session and MemoryCache._quiet_account(session) == account
                        and str(backend.quality) == selection[1]
                        and getattr(backend, '_playback_generation', None) is generation
                        and getattr(session, 'country_code', None) == market)

            check_current(current)
            track = preloaded if preloaded is not None else MemoryCache._catalog_track(session, selection, current)

            check_current(current)
            offers = {}
            dash_error = None
            denied = False
            needs_lossless = False
            get_manifest = getattr(backend, 'get_dash_manifest', None)
            token = None
            if get_manifest and account:
                # The SDK catalog call above may have refreshed this session.
                token = backend._dash_access_token(session)
                try:
                    if token and preloaded is not None and manifest_needed is not None:
                        def still_current():
                            return (current() and validated == ResolutionScope.capture(backend)
                                    and backend._dash_access_token(session) == token)

                        manifest = MemoryCache._session_manifest(get_manifest, track, session,
                                                                 manifest_needed, still_current)
                    else:
                        manifest = get_manifest(track.id, session=session) if token else None
                    if manifest is not None:
                        offers = select_dash(*manifest)
                except (RequestException, ValueError, TimeoutError, ConnectionError) as error:
                    check_current(current)
                    kind = TidalBackend._source_failure_kind(error)
                    status = getattr(getattr(error, 'response', None), 'status_code', None)
                    denied = kind == 'permission' and status == 403
                    dash_error = _source_error('v2 DASH', kind, selection[0])
                    if kind in ('auth', 'rate_limit'):
                        raise dash_error from None
                    if dash_error is None:
                        dash_error = ValueError('TIDAL v2 DASH offer could not be verified')
                    needs_lossless = kind in ('network', 'server')
                    if preloaded is not None:
                        LOG.info('TIDAL DASH manifest unavailable kind=%s status=%s', kind,
                                 status if type(status) is int else None)
                    else:
                        LOG.info('%s; checking the legacy playback source', dash_error)

            def dash_source(codec):
                uri, rate, depth = offers[codec]
                LOG.info('TIDAL selected v2 DASH %s: track_id=%s', codec, selection[0])
                return ResolvedAudio(selection, track, uri, depth, rate, account,
                                     codec=codec, require_codec=True, full_dash_flac=codec == 'FLAC',
                                     allow_persistent_cache=codec == 'FLAC')

            check_current(current)
            if token and backend._dash_access_token(session) != token:
                raise Cancelled('TIDAL playback authorization changed')
            if 'FLAC' in offers and backend._dash_access_token(session) == token:
                return dash_source('FLAC')

            def legacy_source():
                check_current(current)
                if token and backend._dash_access_token(session) != token:
                    raise Cancelled('TIDAL playback authorization changed')
                # Do not request an extra lossy tier after a full AAC offer or
                # a transient error that leaves the lossless offer unresolved.
                catalog = PlaybackCatalogTrack(track, current,
                                               allow_low_request=not needs_lossless and 'AAC' not in offers)
                uri = backend.get_stream_url(catalog)
                check_current(current)
                codec = getattr(backend, '_last_stream_codec', None)
                if uri and (not needs_lossless or codec in ('FLAC', 'ALAC')):
                    depth = int(getattr(backend, '_last_stream_bit_depth', 0) or 0)
                    rate = int(getattr(backend, '_last_stream_sample_rate', 0) or 0)
                    return ResolvedAudio(selection, track, uri, depth, rate, account, codec=codec,
                                         require_codec=getattr(backend, '_last_stream_require_codec', False),
                                         allow_persistent_cache=False)

                failure = getattr(backend, '_last_stream_failure', None)
                if not uri and failure == 'unavailable' and 'AAC' in offers:
                    if backend._dash_access_token(session) == token:
                        return dash_source('AAC')
                    raise ValueError('TIDAL authorization changed during playback source selection')
                error = _source_error('v1 playback', failure, selection[0])
                if error is not None:
                    raise error
                if dash_error is not None:
                    raise dash_error
                raise ValueError('TIDAL did not provide a playable full stream')

            if preloaded is not None:
                # A rejected v2 manifest or an AAC-only full offer warrants a
                # separate check. Neither is permission to skip on its own.
                verify = track if denied or 'AAC' in offers else None
                raise ForegroundResolutionRequired(scope=ResolutionScope.capture(backend),
                                                   resume=legacy_source, verify_track=verify,
                                                   aac_offer=offers.get('AAC'))
            return legacy_source()

    def _retire_next_locked(self, selection):
        job = self.next_downloads.pop(selection, None)
        if job:
            job.cancelled.set()
            if job.encoded:
                job.encoded.close()
                job.encoded = None

    def set_window(self, backend, track_ids):
        keys = {self._selection(backend, track_id) for track_id in track_ids}
        with self.state_lock:
            if keys != self.window:
                self._set_window_locked(keys)

    def _set_window_locked(self, keys):
        self.window = keys
        for key in self.partials.keys() - keys:
            self.partials.pop(key).encoded.close()
        for key, job in list(self.next_downloads.items()):
            if key not in keys and job.claim is None and (not job.finished.is_set()
                    or job.transient_offer()):
                self._retire_next_locked(key)

    def _stored_bytes_locked(self, exclude=None):
        files = [p.encoded for key, p in self.partials.items() if key != exclude]
        files.extend(job.encoded for job in self.next_downloads.values() if job.encoded)
        files.extend(self.ready.values())
        files.extend(self.session_inputs.values())
        files.extend(item for item in (self.active, self.previous) if item)
        return sum(os.fstat(item.fd).st_size for item in files if not item.disk_fd)

    def _ram_ceiling_locked(self, resident, borrow):
        total_limit = self.ram_limit
        basic = min(AUDIO_RAM_BYTES, total_limit, resident + system_headroom())
        if not borrow or total_limit <= AUDIO_RAM_BYTES:
            return basic
        strict_headroom = system_headroom(available_reserve=BORROW_AVAILABLE_RESERVE_BYTES,
                                          free_reserve=BORROW_FREE_RESERVE_BYTES)
        return max(basic, min(total_limit, resident + strict_headroom))

    def _allowance(self, selection, *, foreground, held=0, resume=False, prepared=False,
                   growing_bytes=None):
        # The staging lock serializes audio allocations. A claimed partial is not
        # in the index while it grows, but its existing pages still count once.
        claim = getattr(self._session_worker, "claim", None)
        exclude = selection if resume else None
        with self.state_lock:
            partial = self.partials.get(exclude)
            existing = os.fstat(partial.encoded.fd).st_size if partial and not partial.encoded.disk_fd else 0
            request = self.preparation
            if not (foreground and prepared and request and request.track_id == selection[0]):
                request = None

        def allow(needed):
            with self.state_lock:
                if claim is not None:
                    if getattr(self._session_worker, "claim", None) is not claim or self.preparation is not None:
                        raise Cancelled("retired session allocation")
                    check_current(claim)
                external = growing_bytes() if growing_bytes is not None else existing
                resident = self._stored_bytes_locked(exclude=exclude) + held
                borrow = request is not None and self.preparation is request
                if claim is not None:
                    borrow = foreground and prepared and getattr(claim, "selected", lambda: False)()
                remaining = self._ram_ceiling_locked(resident + external, borrow) - resident
                if needed is not None and needed <= max(0, remaining):
                    return max(0, remaining)
                return self._reclaim_locked(selection, foreground, needed, remaining, prepared)
        return allow

    def _reclaim_locked(self, selection, foreground, needed, remaining, prepared=False):
        victims = self._victims_locked(selection, foreground)
        recoverable = remaining + sum(size for _, _, size in victims)
        if needed is None:
            needed = max(0, recoverable) if prepared else min(MAX_WAV_BYTES, recoverable)
        if needed > recoverable:
            raise AudioCapacityError('TIDAL track exceeds available audio RAM', needed, needed - recoverable)
        for kind, key, size in victims:
            if remaining >= needed:
                break
            if kind == 'stopped':
                self.active.close()
                self.active = self.active_audio = self.active_transport_id = None
            elif kind == 'previous':
                self.previous.close()
                self.previous = self.previous_audio = None
            elif kind == 'partial':
                self.partials.pop(key).encoded.close()
            else:
                self._retire_next_locked(key)
            LOG.info('TIDAL RAM reclaimed %s: track_id=%s bytes=%d', kind, key[0], size)
            remaining += size
        return remaining

    def _victims_locked(self, selection, foreground):
        # Lower ranks are cheaper to recover. Never reclaim active, parked or claimed audio.
        ahead = self.lookahead
        priority = {key: 5 - 2 * i for i, key in enumerate(ahead)}
        cutoff = 99 if foreground else priority.get(selection, 0)
        choices = []
        for key, job in self.next_downloads.items():
            if key != selection and job.encoded and job.claim is None and job.finished.is_set():
                choices.append((priority.get(key, 0), 'prefetch', key, job.encoded))
        for key, part in self.partials.items():
            if key != selection:
                choices.append((priority.get(key, 0), 'partial', key, part.encoded))
        if self.previous and self.previous_audio:
            key = self.previous_audio.selection
            protected = self.preparation and self.preparation.track_id == key[0]
            # Loading the farthest speculative track alone never displaces back navigation.
            if key != selection and not protected and (foreground or
                    (self.previous_audio.codec != 'AAC' and ahead[:1] == (selection,))):
                complete = self.disk.contains if self.ram_daily else self.disk.has_complete_file
                rank = 1 if complete(self.previous_audio) else 4
                choices.append((priority.get(key, rank), 'previous', key, self.previous))
        # SessionAudio clears this generation only after confirmed quiescence.
        if (getattr(self._session_worker, "claim", None) and self.active and self.active_audio
                and self.active_prepared_generation is None):
            choices.append((6, 'stopped', self.active_audio.selection, self.active))
        return [(kind, key, os.fstat(item.fd).st_size)
                for rank, kind, key, item in sorted(choices, key=lambda row: row[0])
                if rank < cutoff and not item.disk_fd]

    def _plan_prefetch_locked(self, backend, selections, before_play):
        self.prefetch_backend = backend
        self.lookahead = selections
        for key, job in list(self.next_downloads.items()):
            if key in selections and job.finished.is_set() and not job.encoded and job.claim is None:
                self._retire_next_locked(key)  # New priority can admit a previously deferred file.
            elif key in selections:
                # Entries most recently wanted stay at the end of the eviction order.
                self.next_downloads[key] = self.next_downloads.pop(key)
            elif job.claim is None:
                if job.finished.is_set() and job.encoded and not job.transient_offer():
                    job.cancelled.set()  # Hide the old background progress.
                else:
                    self._retire_next_locked(key)
        relevant = self.window | set(selections)
        self.encoded_sizes = {key: n for key, n in self.encoded_sizes.items() if key in relevant}
        partial_sizes = {key: os.fstat(part.encoded.fd).st_size for key, part in self.partials.items()
                         if not part.encoded.disk_fd}
        basic_room = min(AUDIO_RAM_BYTES, self.ram_limit) - self._stored_bytes_locked()
        free = min(basic_room, system_headroom())
        if before_play and selections and basic_room >= 0:
            first = selections[0]
            pcm_hits = (self.active_audio, self.previous_audio)
            known = self.encoded_sizes.get(first, 0)
            additional = max(1, known) - partial_sizes.get(first, 0)
            if (first not in self.next_downloads and not any(a and a.selection == first for a in pcm_hits)
                    and additional > free):
                try:
                    free = self._reclaim_locked(first, False, additional, free)
                except AudioCapacityError:
                    pass  # Leave the selected track and all useful recordings intact.
        self.prefetch_budget = PrefetchBudget(free, {key: n for key, n in partial_sizes.items()
                                                    if key in self.partials})
        LOG.info('TIDAL prefetch budget: phase=%s free=%d targets=%s',
                 'before_play' if before_play else 'queue', free, [s[0] for s in selections])

    def plan_lookahead(self, backend, track_ids, current, *, track_id=None):
        if not self.ram_daily:
            return None
        selections = tuple(dict.fromkeys(self._selection(backend, item) for item in track_ids[:2]))
        session = getattr(backend, 'session', None)
        account = self._quiet_account(session)
        plan = QuietLookahead(backend, session, str(backend.quality), account, selections,
                              scope=ResolutionScope.capture(backend),
                              deferred=os.environ.get('SROVA_RAM_WARM_ASYNC') == '1')
        with self.resolution_lock:
            check_current(current)
            with self.state_lock:
                if track_id is None and self.preparation is not None:
                    track_id = self.preparation.track_id
                selected = self._selection(backend, track_id) if track_id is not None else None
                if selected in plan.selections:
                    plan.selections = tuple(key for key in plan.selections if key != selected)
                retired = self._quiet_plan
                if retired:
                    retired.active = False
                    retired.wake.set()
                self._quiet_plan = plan
                self.lookahead = plan.selections
                job = self.next_downloads.get(selected)
                for key, other in list(self.next_downloads.items()):
                    if key != selected and (not other.finished.is_set() or not other.encoded):
                        self._retire_next_locked(key)
            if job:
                while not job.finished.wait(.10):
                    check_current(current)
            # The selected transfer must finish. The staging lock drains all other
            # allocations and the cache window below drains disk I/O. An obsolete
            # worker doing only an SDK lookup or cleanup owns neither resource.
            with self.staging_lock:
                check_current(current)
                self.flush_quiet_cache()
                if not plan.deferred:
                    for selection in plan.selections:
                        self._plan_quiet_source(plan, selection, current)
                self._budget_quiet_plan(plan)
                if plan.sources or (plan.deferred and plan.selections):
                    plan.worker = threading.Thread(target=self._quiet_preload_worker, args=(plan,),
                                                   name='srova-tidal-next-download', daemon=True)
                    plan.worker.start()
        return plan

    def _plan_quiet_source(self, plan, selection, current):
        backend = plan.backend
        with self.state_lock:
            if plan.deferred:
                check_current(current)
            cached = any(audio and audio.selection == selection and audio.account_id == plan.account
                         and audio.authorized(backend) for audio in (self.active_audio, self.previous_audio))
            job = self.next_downloads.get(selection)
            if cached or (job and job.encoded and job.source.account_id == plan.account
                          and self._source_reusable(backend, job.source)):
                return
            if job and job.finished.is_set() and job.claim is None:
                self._retire_next_locked(selection)
        try:
            source = self._shared_source(backend, selection, current, v2_only=plan.deferred)
            check_current(current)
            if not self._source_reusable(backend, source):
                return
            uri = source.uri
            known_flac = (source.codec == 'FLAC' or (source.codec is None
                          and isinstance(uri, str) and provider_url(uri)
                          and urlsplit(uri).path.lower().endswith('.flac')))
            if (known_flac and uri and not self.disk.contains(source)
                    and next(self._quiet_equivalent_sources(backend, source, current, v2_only=plan.deferred),
                             None) is None):
                if isinstance(uri, str) and not plan.deferred:
                    uri = dash_stream(uri) or uri
                if isinstance(uri, DashStream) or provider_url(uri):
                    plan.sources[selection] = source if uri is source.uri else replace(source, uri=uri)
        except Cancelled:
            raise
        except Exception as error:
            LOG.info('TIDAL lookahead deferred: track_id=%s error=%s', selection[0], type(error).__name__)

    def _budget_quiet_plan(self, plan, *, encoded_bytes=0, pcm_bytes=0):
        if plan is None:
            return
        with self.state_lock:
            if self._quiet_plan is not plan:
                return
            resident = self._stored_bytes_locked() + encoded_bytes
            free = min(min(AUDIO_RAM_BYTES, self.ram_limit) - resident, system_headroom()) - pcm_bytes
            part_sizes = {key: os.fstat(self.partials[key].encoded.fd).st_size for key in plan.selections
                          if key in self.partials}
            plan.budget = PrefetchBudget(free, part_sizes)

    @staticmethod
    def _quiet_account(session):
        return str(getattr(getattr(session, 'user', None), 'id', '') or '')

    def _quiet_plan_current_locked(self, plan):
        return (self._quiet_plan is plan and getattr(plan.backend, 'session', None) is plan.session
                and (not plan.scope or plan.scope.accepts_refresh(ResolutionScope.capture(plan.backend)))
                and str(plan.backend.quality) == plan.quality and self._quiet_account(plan.session) == plan.account)

    def activate_lookahead(self, plan, first_data_callback, *, handoff=None, generation=None, targets=()):
        if plan is None:
            return False
        with self.state_lock:
            if not self._quiet_plan_current_locked(plan):
                self._cancel_lookahead_locked(plan)
                return False
            if plan.active or plan.worker is None:
                return False
            if handoff is not None:
                if (not handoff.autoplay or self.preparation is not None or self.failed_handoff
                        or self.active_transport_id != handoff.transport_id or generation is None
                        or self.active_prepared_generation != generation):
                    self._cancel_lookahead_locked(plan)
                    return False
                retained = tuple(dict.fromkeys(self._selection(plan.backend, item) for item in targets[:2]))
                plan.selections = tuple(key for key in retained if key in plan.selections)
                self.lookahead = plan.selections
            plan.active = True
            plan.first_data = first_data_callback
        queued = plan.deferred or self._dispatch_quiet_lookahead(plan)
        plan.wake.set()
        return queued

    def cancel_lookahead(self, plan=None):
        with self.state_lock:
            self._cancel_lookahead_locked(plan)

    def _cancel_lookahead_locked(self, plan=None):
        live = self._quiet_plan
        if live is not None and (plan is None or plan is live):
            live.active = False
            live.wake.set()
            self._quiet_plan = None
            for key, job in list(self.next_downloads.items()):
                if job.quiet_plan is live and job.claim is None and not job.finished.is_set():
                    self._retire_next_locked(key)

    def retain_lookahead(self, backend, track_ids):
        selections = tuple(dict.fromkeys(self._selection(backend, item) for item in track_ids[:2]))
        with self.state_lock:
            plan = self._quiet_plan
            if plan is None or plan.backend is not backend or not self._quiet_plan_current_locked(plan):
                if plan:
                    plan.active = False
                    plan.wake.set()
                    self._quiet_plan = None
                selections = ()
            self.lookahead = selections
            for key, job in list(self.next_downloads.items()):
                if job.quiet_plan and key not in selections and job.claim is None and not job.finished.is_set():
                    self._retire_next_locked(key)
            if plan and self._quiet_plan is plan:
                plan.selections = tuple(key for key in selections if key in plan.selections)

    def _dispatch_quiet_lookahead(self, plan):
        with self.state_lock:
            if (not self._quiet_plan_current_locked(plan) or not plan.active or not plan.budget
                    or any(not job.finished.is_set() for job in self.next_downloads.values())):
                return False
            for key in plan.selections:
                source = plan.sources.get(key)
                if source and key not in self.next_downloads and plan.budget.available_for(key) > 0:
                    plan.sources.pop(key)
                    plan.job = self.next_downloads[key] = NextDownload(key, source=source, quiet_plan=plan)
                    return True
        return False

    def _quiet_preload_worker(self, plan):
        plan.wake.wait()
        if plan.deferred:
            # Resolve and start the nearest missing FLAC before considering the
            # second. Never hold the staging lock during speculative SDK calls.
            for selection in plan.selections:
                def current(key=selection):
                    return (plan.active and self._quiet_plan_current_locked(plan)
                            and key in plan.selections)

                with self.state_lock:
                    if not current() or not plan.budget or not plan.budget.available_for(selection):
                        continue
                try:
                    self._plan_quiet_source(plan, selection, current)
                except Cancelled:
                    continue
                if self._dispatch_quiet_lookahead(plan):
                    self._run_next(plan.backend, plan.job)
                    plan.job = None
            return
        while plan.job is not None:
            with self.state_lock:
                job, plan.job = plan.job, None
            self._run_next(plan.backend, job)
            if not self._dispatch_quiet_lookahead(plan):
                break

    def prefetch(self, backend, track_ids, *, before_play=False):
        if self.ram_daily:
            self.retain_lookahead(backend, track_ids)
            return
        selections = tuple(dict.fromkeys(self._selection(backend, track_id) for track_id in track_ids[:2]))
        with self.state_lock:
            if self.preparation and not (before_play or self.starting):
                return
            if before_play or self.prefetch_budget is None or selections != self.lookahead:
                self._plan_prefetch_locked(backend, selections, before_play)
        if not before_play:
            self._dispatch_prefetch()

    def _dispatch_prefetch(self):
        with self.state_lock:
            backend, selections = self.prefetch_backend, self.lookahead
            if (self.prefetch_budget is None or self.prefetch_budget.free < 0
                    or (self.preparation and not self.starting)):
                return
            cached = {audio.selection for audio in (self.active_audio, self.previous_audio) if audio}
            preparing = self.preparation.track_id if self.preparation else None
            selection = next((s for s in selections if s not in self.next_downloads and s not in cached and s[0] != preparing), None)
            if selection is None:
                return
            if any(not job.finished.is_set() for job in self.next_downloads.values()):
                return
            # If the immediate next file did not fit, wait for a queue/playback event.
            first = self.next_downloads.get(selections[0])
            if first and first.finished.is_set() and first.source and not first.encoded:
                return
            minimum = max(1, self.encoded_sizes.get(selection, 0))
            if self.prefetch_budget.available_for(selection) < minimum:
                return
            job = self.next_downloads[selection] = NextDownload(selection)
        threading.Thread(target=self._run_next, args=(backend, job),
                         name='srova-tidal-next-download', daemon=True).start()

    def _run_next(self, backend, job):
        with self.staging_lock:
            self._stage_next(backend, job)
        if job.quiet_plan is None:
            self.request_prefetch(continuation=True)

    def _stage_next(self, backend, job):
        plan = job.quiet_plan

        def current():
            return (not job.cancelled.is_set() and (source is None or source.authorized(backend)) and (plan is None or
                    (getattr(backend, 'session', None) is plan.session and str(backend.quality) == plan.quality
                     and (not plan.scope or plan.scope.generation is getattr(backend, '_playback_generation', None))
                     and self._quiet_account(plan.session) == plan.account)))

        def first_data():
            from tidal_ram_start import record_phase

            record_phase('flac_first_byte', job.selection[0])
            with self.state_lock:
                if current() and self._quiet_plan_current_locked(plan):
                    callback, plan.first_data = plan.first_data, None
                else:
                    callback = None
            if callback:
                callback()

        encoded = None
        source = None
        known_size = 0
        try:
            check_current(current)
            with self.state_lock:
                budget = plan.budget if plan else self.prefetch_budget
                if budget is None:
                    return
                limit = budget.limit_for(job.selection)
            if plan and self._source_reusable(backend, job.source):
                source = job.source
            else:
                if plan and (plan.deferred or not job.source.authorized(backend)):
                    # An expired deferred offer must not start another SDK call
                    # under the staging lock. Foreground can acquire a fresh one.
                    raise Cancelled('TIDAL lookahead authorization changed')
                source = self._shared_source(backend, job.selection, current)
            if not self._source_reusable(backend, source):
                source = None
                return
            if not source.uri:
                raise ValueError('TIDAL did not resolve the next track')
            progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''),
                                               current, lambda: job.claim is None)
            dash_flac = isinstance(source.uri, DashStream) and source.codec == 'FLAC'
            if not plan and (dash_flac or self.disk.contains(source)):
                with self.disk_io_lock:
                    check_current(current)
                    encoded = self.disk.load_into_ram(source, current, prefetch_limit=limit)
                if encoded or not dash_flac:
                    with self.state_lock:
                        partial = self.partials.pop(job.selection, None)
                    if partial:
                        partial.encoded.close()
                    if encoded:
                        progress('ready', 1, 1)
                        LOG.info('TIDAL disk prefetch ready: track_id=%s bytes=%d',
                                 job.selection[0], os.fstat(encoded.fd).st_size)
                    return
            LOG.info('TIDAL next download started: track_id=%s', job.selection[0])
            limit(1)
            if plan:
                encoded = self._pull_source(source, current, progress, limit, job.selection, first_data=first_data)
            else:
                encoded = self._pull_source(source, current, progress, limit, job.selection)
            check_current(current)
            if encoded:
                progress('ready', 1, 1)
                LOG.info('TIDAL next download ready: track_id=%s bytes=%d',
                         job.selection[0], os.fstat(encoded.fd).st_size)
        except AudioCapacityError as error:
            known_size = error.required or 0
            LOG.info('TIDAL RAM deferred prefetch: track_id=%s needed=%d', job.selection[0], known_size)
        except Cancelled:
            source = None
        except Exception as error:
            source = None
            LOG.warning('TIDAL next download failed: track_id=%s error=%s',
                        job.selection[0], type(error).__name__)
        finally:
            with self.state_lock:
                if (self.next_downloads.get(job.selection) is job and current() and source
                        and source.authorized(backend)):
                    job.source, job.encoded = source, encoded
                    encoded = None
                elif plan:
                    job.source = None
                part = self.partials.get(job.selection)
                retained = job.encoded if job.encoded else (part.encoded if part else None)
                size = os.fstat(retained.fd).st_size if retained else 0
                budget = plan.budget if plan else self.prefetch_budget
                if budget is not None:
                    # A queue edit may have replaced the snapshot while I/O was in flight.
                    budget.finish(job.selection, size)
                if job.selection in self.window or job.selection in self.lookahead:
                    if job.encoded or known_size:
                        self.encoded_sizes[job.selection] = known_size or size
                job.finished.set()
            if encoded:
                encoded.close()

    def start_prefetch(self, schedule, select):
        with self.state_lock:
            self.prefetch_scheduler = schedule
            self.prefetch_selector = select
        self.request_prefetch()

    def request_prefetch(self, *, continuation=False):
        if self.ram_daily:
            return
        with self.state_lock:
            if self.prefetch_selector is None:
                return
            self.refresh_targets |= not continuation
            if self.prefetch_queued:
                return
            self.prefetch_queued = True
            schedule = self.prefetch_scheduler
        schedule(self._refresh_prefetch)

    def _refresh_prefetch(self):
        # GLib runs this once, using the latest queue even after a burst of edits.
        with self.state_lock:
            self.prefetch_queued = False
            select = self.prefetch_selector
            refresh, self.refresh_targets = self.refresh_targets, False
        if select is not None and not refresh:
            self._dispatch_prefetch()
        elif select is not None:
            target = select()
            if target is not None:
                self.prefetch(*target)
        return False

    def resolve(self, backend, track_id, current, *, quiet_plan=None, request=None):
        replacement = None
        if request is not None:
            # Detach before waiting or checking cancellation. No retry, including
            # a retry on the same Preparation, can inherit the first attempt.
            with self.state_lock:
                if self.preparation is not request or request.track_id != str(track_id):
                    raise Cancelled('TIDAL preparation changed')
                replacement, request.replacement = request.replacement, None
                if replacement and (not replacement.owner or replacement.owner() is not request
                                    or not replacement.valid(self, backend, self._selection(backend, track_id))):
                    raise Cancelled('TIDAL replacement expired or changed')
            original = current
            track = replacement.source.track if replacement else None

            def current():
                return (self.preparation is request and original()
                        and getattr(track, 'allow_streaming', None) is not False)
        check_current(current)
        try:
            with self.resolution_lock:
                check_current(current)
                if self.ram_daily:
                    audio = self._resolve_audio(backend, track_id, current, quiet_plan=quiet_plan,
                                                replacement=replacement)
                else:
                    audio = self._resolve_audio(backend, track_id, current)
        except AudioCapacityError as error:
            with self.state_lock:
                if current() and self.preparation and self.preparation.track_id == str(track_id):
                    self.preparation.capacity_error = True
                    self.preparation.shortfall = error.shortfall
            raise
        try:
            # Even a PCM hit waits for a superseded worker's last disk operation.
            with self.disk_io_lock:
                check_current(current)
                if not audio.authorized(backend):
                    raise Cancelled('TIDAL playback authorization changed during preparation')
        except BaseException:
            with self.state_lock:
                unused = self.ready.pop(audio.uri, None)
            if unused:
                unused.close()
            raise
        return audio

    def _resolve_audio(self, backend, track_id, current, *, quiet_plan=None, replacement=None):
        selection = self._selection(backend, track_id)
        prepared = bool(self.prepare_direct and self.prepare_direct())

        def matches(audio):
            if not audio or audio.selection != selection or bool(audio.pcm) != prepared or not audio.authorized(backend):
                return False
            if audio.account_id and (prepared or audio.codec == 'AAC'):
                account = self._authenticated_account(getattr(backend, 'session', None), backend)
                if audio.account_id != account:
                    return False
            if self.ram_daily and prepared:
                self._quiet_pcm_bound(audio.pcm, exact=True)
            return True

        with self.state_lock:
            if matches(self.active_audio):
                LOG.info('TIDAL RAM cache reused current recording')
                return self.active_audio
            if matches(self.previous_audio):
                LOG.info('TIDAL RAM cache reused previous recording: track_id=%s', selection[0])
                return self.previous_audio
            job = self.next_downloads.get(selection)
            if job:
                claim = job.claim = object()
            for other, download in list(self.next_downloads.items()):
                if other != selection and not download.finished.is_set():
                    self._retire_next_locked(other)

        if job:
            self._wait_next(job, claim, current)
        with self.staging_lock:
            if job and not current():
                self._wait_next(job, claim, current)  # release a superseded claim
            check_current(current)
            with self.state_lock:
                pending = None
                if job and self.next_downloads.get(selection) is job and job.claim is claim:
                    self.next_downloads.pop(selection)
                    job.cancelled.set()
                    if job.source:
                        user = getattr(getattr(backend, 'session', None), 'user', None)
                        account = str(getattr(user, 'id', '') or '')
                        if (job.source.selection == selection
                                and (not job.source.account_id or job.source.account_id == account)
                                and self._source_reusable(backend, job.source)):
                            pending = job.source, job.encoded
                        elif job.encoded:
                            job.encoded.close()
                if replacement and pending is None:
                    pending = replacement.take(self, backend, selection), None
            try:
                if self.ram_daily:
                    if not prepared:
                        raise ValueError('RAM daily playback requires native PCM output')
                    return self._stage_quiet_prepared(backend, selection, current, pending, quiet_plan)
                if prepared:
                    return self._stage_prepared(backend, selection, current, pending)
                return self._stage_selected(backend, selection, current, pending)
            finally:
                # Foreground growth is accounted by the next pre-play checkpoint.
                with self.state_lock:
                    self.prefetch_budget = None

    def _foreground_budget(self, selection, claimed_size):
        with self.state_lock:
            owned = self._stored_bytes_locked()
            victims = self._victims_locked(selection, True)
            protected = owned - sum(size for _, _, size in victims)
            request = self.preparation
            ceiling = self._ram_ceiling_locked(owned + claimed_size,
                                               bool(request and request.track_id == selection[0]))
            # A negative budget reports the full shortfall after a limit cut.
            # Releasing outgoing PCM helps only if it can cover all of that shortfall.
            return ceiling - protected

    def _source_shape(self, encoded, source, current):
        shape = flac_shape(encoded.fd)
        if shape is None or not shape[2]:
            payload = run_pcm_worker(['--probe-pcm', encoded.fd, '--probe-codec'], (encoded.fd,), current)
            shape = json.loads(payload)
        else:
            shape = (*shape, 'FLAC')
        if shape is None:
            return None
        rate, channels, frames, exact, source_bit_depth, codec = shape
        if not exact:
            duration = int(getattr(source.track, 'duration', 0) or 0)
            frames = max(frames, duration * rate)
        return rate, channels, frames, exact, source_bit_depth, codec

    def _allow_prepared_s16(self, source_bit_depth):
        return bool(source_bit_depth in (16, 24) and self.prepare_direct_format
                    and self.prepare_direct_format('S16LE'))

    def _stage_quiet_cache(self, source, encoded, current):
        if not source.cache_key() or encoded.from_disk:
            return None
        with self.disk_io_lock, self._music_cache_window():
            if self.disk.contains(source) or os.fstat(encoded.fd).st_size > self.disk.limit:
                return None
            try:
                staged = self._copy_to_disk(encoded, current)
                try:
                    os.fsync(staged.fd)
                    with self.disk._locked_directory(fcntl.LOCK_EX) as directory_fd:
                        os.fsync(directory_fd)
                    extent = os.fstat(staged.fd)
                    item = QuietCacheStage(source, staged.temporary_path, self.disk._entry_identity(extent))
                    self._quiet_pending.append(item)
                    staged.temporary_path = None
                    self._quiet_disk_bytes = self.disk.quota_used_bytes()
                    return item
                finally:
                    staged.close()
            except (AudioCapacityError, OSError) as error:
                LOG.info('TIDAL could not stage music cache: %s', error)
        return None

    def flush_quiet_cache(self):
        if not self.ram_daily:
            return
        with self.disk_io_lock:
            if not self._quiet_pending and not self._quiet_equivalence_dirty:
                return
            with self._music_cache_window():
                for item in self._quiet_pending:
                    try:
                        fd = os.open(item.path, os.O_RDONLY | os.O_NOFOLLOW)
                        staged = Recording(fd, disk_fd=True)
                        try:
                            if self.disk._entry_identity(os.fstat(fd)) != item.identity:
                                continue
                            staged.temporary_path = item.path
                            if item.validated:
                                fcntl.flock(fd, fcntl.LOCK_EX)
                                self.disk.save(item.source, staged, lambda: True)
                                stamp = self.disk._stamp(os.fstat(fd))
                                evidence = self.disk.evidence(item.source)
                                with self.state_lock:
                                    request = self.preparation
                                    if request and request.replacement:
                                        request.replacement.note_promotion(item.source, evidence, stamp)
                        finally:
                            staged.close()
                    except FileNotFoundError:
                        continue
                self._quiet_disk_bytes = self.disk.quota_used_bytes()
                if self._quiet_equivalence_dirty:
                    try:
                        self._quiet_equivalence.save(self._quiet_equivalence_path)
                    except OSError as error:
                        LOG.info('TIDAL could not publish cache equivalence index: %s', error)
                    else:
                        self._quiet_equivalence_dirty = False
            self._quiet_pending.clear()

    def _single_session_transfer(self, dash):
        return getattr(self._session_worker, "claim", None) is not None and _missing_dash_expiry(dash)

    def _dash_init(self, source, current):
        from tidal_cache_equivalence import FMP4_INIT_LIMIT

        dash = source.uri
        with dash.initial.lock:
            check_current(current)
            _media_expiry(dash)
            if dash.initial.data is None:
                try:
                    transfer = getattr(getattr(self._session_worker, 'claim', None), 'transfer', None)
                    if transfer is not None:
                        limit = self._allowance(source.selection, foreground=True, prepared=True,
                                                growing_bytes=transfer.growing_bytes)
                        try:
                            data = transfer.initialization(source, current=current, limit=limit)
                        except Cancelled:
                            if source.grant and source.grant.revoked.is_set():
                                self._forget_media(dash)
                            raise
                    elif self._single_session_transfer(dash):
                        data = read_part(dash.initialization, current, FMP4_INIT_LIMIT, 1)
                    else:
                        data = read_part(dash.initialization, current, FMP4_INIT_LIMIT)
                except (OSError, ValueError):
                    self._forget_media(dash)
                    if transfer is not None:
                        raise Cancelled("Rust initialization unavailable") from None
                    raise
                check_current(current)
                dash.initial.data = bytes(data)
            return dash.initial.data

    def _quiet_cache_entries(self, backend, source, current, include_original):
        """Yield a None sentinel for the original between proven upgrades and peers."""
        from tidal_cache_equivalence import flac_init_identity

        isrc = getattr(source.track, 'isrc', None)
        key = source.cache_key()
        shape = source.sample_rate, source.bit_depth
        original = include_original and key in self.disk.entries
        if not key or not source.full_dash_flac or not isinstance(source.uri, DashStream):
            if original:
                yield None
            return

        def possible(upgrades_only):
            return self._quiet_equivalence.has_candidate(
                isrc, self.disk.entries, exclude_key=key, exclude_track_id=source.selection[0],
                requested_shape=shape, upgrades_only=upgrades_only)

        if original and not possible(True):
            yield None  # No init or alias lookup unless the original file actually fails.
            original = False
        if original or possible(False):
            try:
                requested = flac_init_identity(self._dash_init(source, source.guarded(backend, current)))
                check_current(source.guarded(backend, current))
            except (AudioCapacityError, OSError, ValueError) as error:
                if self._single_session_transfer(source.uri):
                    if isinstance(error, AudioCapacityError):
                        # This is a metadata probe limit, not a playback budget.
                        raise ValueError("DASH initialization exceeds probe limit") from error
                    raise
                requested = None
            if requested is not None and requested.shape == shape:
                for entry in self._quiet_equivalence.candidates(isrc, requested, self.disk.entries):
                    if entry.cache_key == key or entry.track_id == source.selection[0]:
                        continue
                    if original and entry.identity.shape == shape:
                        yield None
                        original = False
                    yield entry
        if original:
            yield None

    def _quiet_equivalent_sources(self, backend, source, current, *, include_original=False, v2_only=False):
        from tidal_cache_equivalence import flac_init_identity

        # A flat pass avoids following redirects or inferring transitive equivalence.
        # Several historical shapes of a recording share one current SDK lookup.
        resolved = {}
        for entry in self._quiet_cache_entries(backend, source, current, include_original):
            if entry is None:
                yield source, None
                continue
            try:
                check_current(current)
                if entry.track_id not in resolved:
                    resolved[entry.track_id] = None
                    selection = (entry.track_id, source.selection[1])
                    if getattr(self._session_worker, "claim", None) is not None:
                        resolved[entry.track_id] = self._session_offer(backend, selection, current)
                    else:
                        resolved[entry.track_id] = self._shared_source(backend, selection, current, v2_only=v2_only)
                candidate = resolved[entry.track_id]
                if (candidate is None or candidate.account_id != source.account_id or not candidate.full_dash_flac
                        or not isinstance(candidate.uri, DashStream) or candidate.cache_key() != entry.cache_key
                        or (candidate.sample_rate, candidate.bit_depth) != entry.identity.shape
                        or not entry.matches_isrc(getattr(candidate.track, 'isrc', None))):
                    continue
                fresh = flac_init_identity(self._dash_init(candidate, candidate.guarded(backend, current)))
                if not source.authorized(backend) or not candidate.authorized(backend):
                    raise Cancelled('TIDAL authorization changed during initialization')
                if fresh == entry.identity:
                    yield candidate, entry.identity
            except Cancelled:
                raise
            except Exception as error:
                LOG.info('TIDAL cache equivalent could not be authorized: %s', type(error).__name__)

    def _read_quiet_cache(self, source, current, allowance):
        with self.disk_io_lock, self._music_cache_window():
            check_current(current)
            encoded = self.disk.load_into_ram(source, current, prefetch_limit=allowance, selected=True, seal=True)
            if encoded is not None:
                try:
                    touched = self.disk.save(source, encoded, current)
                    if touched and source.grant and source.grant.live():
                        grant = source.grant
                        key = grant.scope, source.selection
                        with self._source_lock:
                            if self._sources.get(key) is source and self.disk.evidence(source) == touched:
                                # Preserve the original deadline, credential and revocation event.
                                self._sources[key] = replace(source, grant=replace(grant, evidence=touched))
                except BaseException:
                    encoded.close()
                    raise
            return encoded

    @contextmanager
    def _session_claim(self, current):
        check_current(current)
        self._session_worker.claim = current
        try:
            yield
        finally:
            del self._session_worker.claim

    def _session_offer(self, backend, selection, current):
        # The one-shot ticket never crosses worker or retry boundaries.
        fresh = []
        try:
            source = self._shared_source(backend, selection, current, v2_only=True, on_fresh=fresh.append)
        except ForegroundResolutionRequired as deferred:
            track = deferred.verify_track
            selected = getattr(current, 'selected', lambda: False)
            if track is not None and selected():
                scope = deferred.scope

                def valid():
                    return (current() and selected() and scope is not None and scope.shareable()
                            and scope == ResolutionScope.capture(backend) and str(track.id) == selection[0])

                check_current(valid)
                offers = []
                try:
                    confirmed = backend.confirms_lossy_only(track, valid, aac=offers)
                except Exception:
                    # Denial, timeout, invalid metadata or account changes
                    # are not evidence that this recording lacks lossless.
                    confirmed = False
                check_current(valid)
                if confirmed:
                    source = self._session_aac_offer(deferred, selection, offers)
                    if source is not None:
                        check_current(valid)
                        return source
                    raise NoLosslessSource() from None
                raise ForegroundResolutionRequired() from None
            raise
        if fresh:
            return fresh[0].take(self, backend, selection)
        if (not isinstance(source.uri, DashStream) or not source.full_dash_flac
                or getattr(source.track, "allow_streaming", None) is False
                or not self._source_reusable(backend, source)):
            raise Cancelled("unverified session source")
        return source

    @staticmethod
    def _session_aac_offer(deferred, selection, offers):
        """One foreground-only RAM input. Never share its URL or persist audio."""
        candidates = [(rank, uri, 0) for rank, uri in offers]
        if deferred.aac_offer:
            dash, rate, _ = deferred.aac_offer
            if dash.timescale and dash.starts and dash.starts[0] is not None and dash.representation:
                candidates.append((320, dash, rate))
        for _, uri, rate in sorted(candidates, key=lambda v: v[0], reverse=True):
            try:
                if isinstance(uri, str):
                    parsed = urlsplit(uri)
                    if (not provider_url(uri) or parsed.port not in (443, None) or parsed.username is not None
                            or parsed.fragment or '\\' in uri or any(ord(c) <= 32 for c in uri)):
                        continue
                expiry = _media_expiry(uri)
                if expiry is None:
                    if isinstance(uri, DashStream):
                        if not _missing_dash_expiry(uri):
                            continue
                    elif re.search(r'(?:^|[&~=;])\s*(?:expires|exp)\s*(?=[=&~;]|$)',
                                   unquote(urlsplit(uri).query), re.I):
                        continue
            except ValueError:
                continue
            grant = SourceGrant(deferred.scope, expiry, time.monotonic() + SOURCE_REUSE_SECONDS, ())
            LOG.info('TIDAL selected FULL AAC fallback: track_id=%s', selection[0])
            return ResolvedAudio(selection, deferred.verify_track, uri, 0, rate, deferred.scope.account,
                                 codec='AAC', require_codec=True, allow_persistent_cache=False,
                                 grant=grant, aac_once=threading.Lock())
        return None

    def _prefer_exact_disk(self, source):
        return not self._quiet_equivalence.has_candidate(
            getattr(source.track, 'isrc', None), self.disk.entries, exclude_key=source.cache_key(),
            exclude_track_id=source.selection[0], requested_shape=(source.sample_rate, source.bit_depth),
            upgrades_only=True)

    def _local_read_valid(self, backend, source, remaining=0):
        read, grant = source.disk_read, source.grant
        return (read.session is backend.session and read.key == source.cache_key()
                and grant.scope.shareable() and time.monotonic() + remaining < grant.deadline
                and getattr(source.track, 'allow_streaming', None) is not False
                and self._grant_matches(backend, source) and self._prefer_exact_disk(source))

    def disk_offer_due(self, backend, source, remaining):
        """RAM-only. A one-use DASH address cannot be held across the playing track."""
        grant = source.grant
        if not grant or source.pcm or not self.ram_daily or not self.disk.contains(source):
            return False
        if source.disk_read and self._local_read_valid(backend, source, remaining):
            return False
        if not self._grant_matches(backend, source):
            return False
        return (not self._source_reusable(backend, source)
                or time.time() + remaining >= grant.expires
                or time.monotonic() + remaining >= grant.deadline)

    def prepare_disk_offer(self, backend, source, current):
        """Resolve only metadata. Bind a fresh one-shot offer to this exact deferred input."""
        def valid():
            return current() and self._grant_matches(backend, source)

        valid.lookup_phase = 'ahead'
        check_current(valid)
        fresh = []
        offer = self._shared_source(backend, source.selection, valid, v2_only=True,
                                    on_fresh=fresh.append, replace_offer=source)
        check_current(valid)
        if (not fresh or offer is not fresh[0].source or offer.cache_key() != source.cache_key()
                or offer.grant.scope != source.grant.scope):
            # Signed, reusable offers were already published by _shared_source.
            return None
        ticket = fresh[0]
        ticket.owner = source
        return ticket

    def session_source(self, backend, track_id, current):
        with self._session_claim(current):
            return self._session_source(backend, track_id, current)

    def _session_source(self, backend, track_id, current):
        """Acquire RAM or defer indexed disk access to a stopped output window."""
        check_current(current)
        if notify := getattr(current, 'note_activity', None):
            notify('resolve')
        hit = self.select_cached_prepared(backend, track_id, renewal=getattr(current, 'renewal', None))
        if hit:
            return hit.audio, None
        selection = self._selection(backend, track_id)
        source = self._session_offer(backend, selection, current)
        guarded = source.guarded(backend, current)
        note_title = getattr(current, "note_title", None)
        if note_title and guarded():
            try:
                note_title(getattr(source.track, "name", None))
            except Exception:
                pass  # Optional display information cannot interrupt ingestion.
        # The original FULL check can authorize this exact local read. Discard
        # the unshareable transport URL instead of reusing it across tracks.
        if (self.ram_daily and source.grant and source.grant.expires is None
                and source.full_dash_flac and isinstance(source.uri, DashStream)
                and source.uri.initial.data is None and not source.uri.initial.revoked
                and _missing_dash_expiry(source.uri) and all(source.grant.evidence)
                and self._grant_matches(backend, source) and self._prefer_exact_disk(source)):
            check_current(guarded)
            read = _DiskRead(backend.session, source.cache_key())
            return replace(source, uri=None, disk_read=read), None
        # Authorize an indexed alternative using only RAM and manifest reads.
        # The stopped window repeats eligibility and opens the actual file.
        # During the selected recheck a ready backup may still occupy the
        # only RAM input slot. The stopped-window path can pull a restored
        # primary after the owner has released that backup.
        if getattr(current, 'defer_input', False) or self.disk.contains(source) or next(
                self._quiet_equivalent_sources(backend, source, guarded, v2_only=True), None) is not None:
            check_current(guarded)
            return source, None
        with self.staging_lock:
            check_current(guarded)
            # A prefetch may be promoted while this very transfer is running.
            # Retire its proof as soon as the pull returns, even on failure.
            active = True
            selected = getattr(current, 'selected', lambda: True)
            progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''),
                                               lambda: active and guarded(), lambda: not selected())
            try:
                limit = self._allowance(selection, foreground=True, resume=True, prepared=True)
                if notify:
                    notify('download')
                encoded = self._pull_source(source, guarded, progress, limit, selection)
            finally:
                active = False
            if encoded is None:
                raise ValueError('no complete RAM input')
            try:
                check_current(guarded)
                self._session_peak(source, encoded, current)
                with self.state_lock:
                    if (renewal := getattr(current, 'renewal', None)) is not None and not encoded.from_disk:
                        encoded.session_proof = source, self._sealed_identity(encoded), ref(renewal)
                    self.session_inputs[id(encoded)] = encoded
            except BaseException:
                encoded.close()
                raise
            return source, encoded

    def _session_peak(self, source, encoded, current):
        # Only trust exact STREAMINFO from RAM. No codec worker or disk probe
        # while A plays. Unknown duration is budgeted with slack after stop.
        from tidal_cache_equivalence import FMP4_INIT_LIMIT, flac_init_identity

        if encoded.disk_fd:
            raise ValueError("session requires RAM input")
        if source.codec == 'AAC':
            return  # No container or decoder work until the stopped session.
        shape = flac_shape(encoded.fd)
        if shape is None and source.full_dash_flac:
            identity = flac_init_identity(os.pread(encoded.fd, FMP4_INIT_LIMIT, 0))
            if identity:
                shape = identity.sample_rate, identity.channels, identity.frames, True, identity.bit_depth
        if not shape or not shape[2] or shape[0] not in PREPARED_RATES or shape[1] != 2:
            return
        if source.full_dash_flac and (shape[0] < source.sample_rate or shape[4] < source.bit_depth):
            return  # Invalid formats are decode errors, never skip reasons.
        width = 8
        if self.prepare_direct_format and not self.prepare_direct_format("S32LE"):
            if shape[4] != 16 or not self.prepare_direct_format("S16LE"):
                return
            width = 4
        size = os.fstat(encoded.fd).st_size
        needed = size + shape[2] * width + PCM_WORKSPACE_BYTES
        with self.state_lock:
            check_current(current)
            resident = self._stored_bytes_locked()
            ceiling = self._ram_ceiling_locked(resident + size, getattr(current, "selected", lambda: False)())
            victims = self._victims_locked(source.selection, True)
            # A remains pinned during download, but is reclaimable for PCM.
            protected = resident - sum(n for _, _, n in victims)
            if self.active and self.active_prepared_generation is not None:
                protected -= os.fstat(self.active.fd).st_size
            if needed + protected > ceiling:
                raise AudioCapacityError("session PCM exceeds RAM", needed, needed + protected - ceiling)

    def release_session_input(self, encoded):
        if encoded is not None:
            with self.state_lock:
                owned = self.session_inputs.pop(id(encoded), None)
            if owned is not None:
                owned.close()

    def session_decode(self, backend, source, encoded, current, *, handoff=None):
        with self._session_claim(current):
            if notify := getattr(current, 'note_activity', None):
                notify('read' if encoded is None else 'decode')
            # A completed job can still be current. Retire only this decode's
            # progress (including deferred cache preparation), never a newer
            # writer in the same foreground slot.
            active = True
            try:
                audio = self._session_decode(backend, source, encoded, lambda: active and current(), handoff)
                if (renewal := getattr(current, 'renewal', None)) is not None and not source.pcm:
                    with self.state_lock:
                        recording = self.ready.get(audio.uri)
                        if recording:
                            identity = self._verified_prepared_identity(audio, recording)
                            recording.session_proof = audio, identity, ref(renewal)
                return audio
            finally:
                active = False

    def _session_decode(self, backend, source, encoded, current, handoff=None):
        """Take a registered input only after the disk window successfully opens."""
        original = source.guarded(backend, current)
        renewal = getattr(self._session_worker.claim, 'renewal', None)
        resident = (encoded is not None or source.pcm is not None) and not source.authorized_for_replay(backend, renewal)
        if resident:
            with self.state_lock:
                if not self.session_resident_locked(backend, source, encoded, renewal):
                    raise Cancelled('TIDAL resident input changed')
            # The session guard still validates the current login. Never apply
            # this exception to a deferred disk read or a transport offer.
            original = current
        check_current(original)
        if source.disk_read:
            read = source.disk_read
            if encoded is not None or source.pcm or source.uri or not read.consumed.acquire(blocking=False):
                raise Cancelled('Local TIDAL selection retired')

            def local_current():
                return (original() and read.session is backend.session and not source.grant.revoked.is_set()
                        and getattr(source.track, 'allow_streaming', None) is not False)

            with self.staging_lock:
                check_current(local_current)
                if handoff is None and self._local_read_valid(backend, source):
                    audio = self._stage_quiet_prepared(backend, source.selection, local_current, (source, None), None)
                    if audio is not None:
                        LOG.info('TIDAL cache lookup phase=local')
                        return audio
            # A missing, changed or rejected file requires a new offer. Never
            # send the disk-only selection to the downloader or a peer probe.
            check_current(local_current)
        if (encoded is None and not source.pcm and source.aac_once is None
                and not self._source_reusable(backend, source)):
            # The RAM index hit may outlive its signed media URL. Refresh before
            # either verifying a peer or falling back to the original download.
            check_current(original)
            if (handoff is not None and handoff.owner is source
                    and self._grant_matches(backend, source)
                    and handoff.valid(self, backend, source.selection)):
                source = handoff.take(self, backend, source.selection)
                LOG.info('TIDAL cache lookup phase=handoff')
            else:
                original.lookup_phase = 'selected'
                source = self._session_offer(backend, source.selection, original)
        guarded = original if resident else source.guarded(backend, original)
        with self.staging_lock:
            check_current(guarded)
            if source.pcm:
                if self.ram_daily:
                    self._quiet_pcm_bound(source.pcm, exact=True)
                return source
            if encoded is None:
                return self._stage_quiet_prepared(backend, source.selection, guarded, (source, None), None)
            self.flush_quiet_cache()
            progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''), guarded)
            with self.state_lock:
                owned = self.session_inputs.pop(id(encoded))
            return self._prepare_quiet_source(source, owned, guarded, progress, None)

    def _discard_quiet_cache(self, source, encoded, current):
        # The path may already hold another writer's replacement after the RAM copy.
        if encoded.disk_identity is None:
            return
        with self.disk_io_lock, self._music_cache_window():
            check_current(current)
            self.disk.discard(source, expected_identity=encoded.disk_identity)
            self._quiet_disk_bytes = self.disk.quota_used_bytes()

    def _cache_guard(self, source, backend, current):
        authorized = source.guarded(backend, current)
        if source.grant is None or getattr(self._session_worker, 'claim', None) is None:
            return authorized
        # A media denial can retire a grant without changing the SDK account.
        return lambda: authorized() and not source.grant.revoked.is_set()

    def _quiet_cache_inputs(self, backend, source, current, pending):
        if pending is not None:
            yield source, pending, None
            return

        from tidal_cache_equivalence import FMP4_INIT_LIMIT, flac_init_identity

        allowance = self._allowance(source.selection, foreground=True, prepared=True)
        session = getattr(self._session_worker, "claim", None) is not None
        for candidate, identity in self._quiet_equivalent_sources(
                backend, source, current, include_original=True, v2_only=session):
            guarded = self._cache_guard(candidate, backend, current)
            try:
                encoded = self._read_quiet_cache(candidate, guarded, allowance)
            except AudioCapacityError:
                if candidate is source:
                    raise
                continue
            if encoded is None:
                continue
            # An upgrade probe can also disprove the original file. Never
            # fetch an initialization solely to confirm an ordinary exact hit.
            if candidate is source and source.full_dash_flac and isinstance(source.uri, DashStream):
                initial = source.uri.initial.data
                if initial is not None:
                    identity = flac_init_identity(initial)
            if identity is not None:
                try:
                    actual = flac_init_identity(os.pread(encoded.fd, FMP4_INIT_LIMIT, 0))
                except OSError:
                    encoded.close()
                    continue
                if actual != identity:
                    encoded.close()
                    self._discard_quiet_cache(candidate, encoded, guarded)
                    continue
            yield candidate, encoded, identity

    def _stage_quiet_prepared(self, backend, selection, current, pending, plan):
        self.flush_quiet_cache()
        source, encoded = pending if pending else (self._shared_source(backend, selection, current), None)
        current = self._cache_guard(source, backend, current)
        progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''), current)
        for candidate, item, identity in self._quiet_cache_inputs(backend, source, current, encoded):
            guarded = self._cache_guard(candidate, backend, current)
            try:
                audio = self._prepare_quiet_source(candidate, item, guarded, progress, plan, identity)
            except AudioCapacityError:
                if candidate is source:
                    raise
                continue
            except ValueError as error:
                if candidate is source:
                    # Size, inode and any fresh init mismatch are handled on
                    # read. A session conversion failure does not prove damage.
                    if not item.from_disk:
                        raise
                    if (source.full_dash_flac and getattr(self._session_worker, 'claim', None) is not None
                            and not isinstance(error, (InvalidCachedFlac, CachedAacOfferUnconfirmed))):
                        raise
                    self._discard_quiet_cache(source, item, current)
                    LOG.info('TIDAL retrying invalid cached FLAC: %s', error)
                continue
            if candidate is source:
                return audio
            LOG.info('TIDAL equivalent cache reused: track_id=%s cache_track_id=%s rate=%d',
                     selection[0], candidate.selection[0], audio.pcm.rate)
            return replace(audio, selection=selection, track=source.track)
        check_current(current)
        if source.disk_read:
            return None
        limit = self._allowance(selection, foreground=True, resume=True, prepared=True)
        encoded = self._pull_source(source, current, progress, limit, selection)
        if encoded is None:
            raise ValueError('TIDAL audio format cannot be prepared in RAM')
        return self._prepare_quiet_source(source, encoded, current, progress, plan)

    def _quiet_pcm_bound(self, pcm, exact, verified_frames=None):
        # L3 byte positions are u32. Leave room for a complete last frame.
        width = pcm.frame_bytes
        ceiling = min(self.pcm_limit, (1 << 32) - 1) // width * width
        # A rounded duration can err in either direction. Reject only proven
        # excess before decoding and cap the worker even inside the slack window.
        slack = 0 if exact else PCM_DURATION_SLACK_SECONDS * pcm.rate
        minimum_frames = verified_frames if verified_frames is not None else max(0, pcm.frames - slack)
        if minimum_frames * width > ceiling:
            required = minimum_frames * width
            raise AudioCapacityError('TIDAL PCM exceeds the single-track limit', required, required - ceiling)
        return min(ceiling, (pcm.frames + slack) * width)

    def _prepare_quiet_source(self, source, encoded, current, progress, plan, expected_identity=None):
        from tidal_ram_start import record_phase

        try:
            if encoded.disk_fd:
                raise ValueError('RAM daily decode requires a complete RAM input')
            source, shape, codec = self._probe_selected_source(source, encoded, current)
            if (shape is None or shape[0] not in PREPARED_RATES or shape[1] != 2 or shape[2] <= 0
                    or (codec == 'FLAC' and shape[4] not in (16, 24))):
                raise InvalidRecordingError('TIDAL audio native PCM format could not be verified')
            rate, channels, frames, exact, bit_depth, *_ = shape
            session_flac = source.full_dash_flac and getattr(self._session_worker, 'claim', None) is not None
            cached_session = encoded.from_disk and session_flac
            if source.full_dash_flac and (codec != 'FLAC' or rate < source.sample_rate
                                          or bit_depth < source.bit_depth):
                if cached_session:
                    raise InvalidCachedFlac('Cached FLAC does not meet the selected native format')
                raise InvalidRecordingError('TIDAL native PCM falls below the selected DASH FLAC format')
            expected_shape = expected_identity.shape if expected_identity else None
            verified_frames = expected_identity.frames if expected_identity else None
            if session_flac and expected_identity is None:
                # The local STREAMINFO constrains decoding, never authorization.
                # Keep this bound even if the dedicated worker cannot start.
                from tidal_cache_equivalence import FMP4_INIT_LIMIT, flac_init_constraints

                expected_shape, verified_frames, expected_identity = flac_init_constraints(
                    os.pread(encoded.fd, FMP4_INIT_LIMIT, 0))
                if (verified_frames and not exact
                        and verified_frames > frames + PCM_DURATION_SLACK_SECONDS * rate):
                    raise ValueError('TIDAL FLAC exceeds the prepared duration bound')
            if verified_frames is not None:
                if (codec != 'FLAC' or (rate, bit_depth) != expected_shape
                        or (exact and frames != verified_frames)):
                    if cached_session:
                        raise InvalidCachedFlac('Cached FLAC conflicts with the verified initialization')
                    raise ValueError('TIDAL cache format conflicts with the verified FLAC initialization')
                # The verified STREAMINFO count supersedes a rounded provider duration.
                if cached_session or os.environ.get('SROVA_SESSION_FLAC_GST') == '1':
                    frames, exact = verified_frames, True
            claim = getattr(self._session_worker, 'claim', None)
            input_ready = getattr(claim, 'input_ready', None)
            if input_ready:
                input_ready(current)
                check_current(current)
            if notify := getattr(claim, 'note_activity', None):
                notify('decode')
            sample_format = 'S32LE'
            if self.prepare_direct_format and not self.prepare_direct_format(sample_format):
                if bit_depth != 16 or not self.prepare_direct_format('S16LE'):
                    raise ValueError('TIDAL native PCM format is unsupported by the output')
                sample_format = 'S16LE'
            bitrate = shape[6] if codec == 'AAC' and len(shape) > 6 else None
            pcm = PreparedPcm(rate, rate, channels, frames, sample_format, bit_depth, codec, bitrate)
            pcm_limit = self._quiet_pcm_bound(pcm, exact, verified_frames)
            size = os.fstat(encoded.fd).st_size
            allowance = self._allowance(source.selection, foreground=True, held=size, prepared=True)
            allowance(pcm_limit + PCM_WORKSPACE_BYTES)
            # No publishable cache file exists until this source completes decoding.
            staged = self._stage_quiet_cache(source, encoded, current) if codec == 'FLAC' else None
            record_phase('cache_drained', source.selection[0])
            self._budget_quiet_plan(plan, encoded_bytes=size, pcm_bytes=pcm_limit)
            identity = expected_identity if (encoded.from_disk or staged is not None) else None
            if (not session_flac and identity is None and source.full_dash_flac
                    and (staged is not None or encoded.from_disk)):
                from tidal_cache_equivalence import FMP4_INIT_LIMIT, flac_init_identity

                identity = flac_init_identity(os.pread(encoded.fd, FMP4_INIT_LIMIT, 0))
            owned, encoded = encoded, None
            uri = self._prepare_pcm(owned, current, source, progress, (pcm, exact, pcm_limit), quiet_stage=staged,
                                    verified_frames=verified_frames)
            if identity is not None and self._quiet_equivalence.remember(
                    source.cache_key(), source.selection[0], getattr(source.track, 'isrc', None), identity):
                self._quiet_equivalence_dirty = True
            with self.state_lock:
                pcm = self.ready[uri].pcm
            return replace(source, uri=uri, pcm=pcm, disk_read=None)
        except (AudioCapacityError, Cancelled) as error:
            if encoded is not None and self._retain_encoded(source, encoded, error):
                encoded = None
            raise
        finally:
            if encoded is not None:
                encoded.close()

    def _stage_prepared(self, backend, selection, current, pending):
        source, encoded = pending if pending else (self._shared_source(backend, selection, current), None)
        current = source.guarded(backend, current)
        progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''), current)
        if encoded is None:
            with self.disk_io_lock:
                check_current(current)
                encoded = self.disk.load_into_ram(source, current, direct=True)
        if encoded is not None and encoded.from_disk:
            try:
                return self._prepare_selected_source(source, encoded, current, progress)
            except CachedAacOfferUnconfirmed:
                encoded = None
            except ValueError as error:
                self._discard_failed_cached_source(source, encoded, current, error)
                encoded = None
        if encoded is None:
            encoded = self._pull_source(source, current, progress, None, selection, spill=True,
                                        anonymous=source.codec == 'AAC')
        if encoded is None:
            raise ValueError('TIDAL audio format cannot be prepared in RAM')
        return self._prepare_selected_source(source, encoded, current, progress)

    def _discard_failed_cached_source(self, source, encoded, current, error):
        LOG.warning('Retrying unusable cached TIDAL track: %s', error)
        if encoded.disk_identity is not None:
            with self.disk_io_lock:
                check_current(current)
                self.disk.discard(source, expected_identity=encoded.disk_identity)

    def _probe_selected_source(self, source, encoded, current, *, prepared=True):
        check_current(current)
        if (self.ram_daily and source.codec == 'AAC'
                and getattr(self._session_worker, 'claim', None) is not None):
            if encoded.disk_fd or encoded.from_disk or source.full_dash_flac:
                raise ValueError('AAC session requires a fresh RAM input')
            rate, frames, bitrate = _session_aac_worker(encoded.fd, current)
            if source.sample_rate and rate != source.sample_rate:
                raise InvalidRecordingError('AAC sample rate differs from the selected source')
            duration = int(getattr(source.track, 'duration', 0) or 0)
            frames = max(frames, duration * rate)
            shape = rate, 2, frames, False, None, 'AAC', bitrate or None
            return replace(source, require_codec=False, sample_rate=rate, bit_depth=0), shape, 'AAC'
        # The legacy WAV path only needs codec evidence for caching.
        if not prepared and os.pread(encoded.fd, 4, 0) == b'fLaC':
            shape, codec = None, 'FLAC'
        else:
            try:
                shape = self._source_shape(encoded, source, current)
            except ValueError:
                if prepared or source.require_codec:
                    raise
                shape = None  # The legacy decoder still decides whether it can play.
            codec = shape[5] if shape and len(shape) > 5 else None
        if codec == 'AAC':
            if not self.ram_daily:
                with self.disk_io_lock:
                    check_current(current)
                    if encoded.disk_identity is not None:
                        self.disk.discard(source, expected_identity=encoded.disk_identity)
                    # Keep the anonymous inode's space reserved after stripping its pathname.
                    self.disk.anonymize_staged_audio(encoded, current)
            if encoded.from_disk and source.codec != 'AAC':
                raise CachedAacOfferUnconfirmed('Current TIDAL stream does not confirm cached AAC')
        if isinstance(source.uri, DashStream) and codec != source.codec:
            if (encoded.from_disk and source.full_dash_flac and codec == 'ALAC'
                    and getattr(self._session_worker, 'claim', None) is not None):
                raise InvalidCachedFlac('Cached codec contradicts the selected DASH FLAC')
            raise InvalidRecordingError('TIDAL DASH audio did not match the selected codec')
        if source.require_codec and codec not in ('AAC', 'FLAC', 'ALAC'):
            raise InvalidRecordingError('Could not verify AAC or lossless audio for TIDAL playback')
        return replace(source, codec=codec, require_codec=False) if codec else source, shape, codec

    def _prepare_selected_source(self, source, encoded, current, progress):
        try:
            source, shape, codec = self._probe_selected_source(source, encoded, current)
            prepared = None
            if shape is not None and shape[0] in PREPARED_RATES and shape[1] == 2 and shape[2] > 0:
                rate, channels, frames, exact, source_bit_depth, *_ = shape
                size = os.fstat(encoded.fd).st_size
                allow_s16 = self._allow_prepared_s16(source_bit_depth)
                allow_disk = True
                retry_ram = True
                # One retry for lost RAM headroom and one RAM-only fallback if disk staging fails.
                for attempt in range(3):
                    check_current(current)
                    held = 0 if encoded.disk_fd else size
                    budget = self._foreground_budget(source.selection, held)
                    output_rate, disk, sample_format = plan_prepared_pcm(
                        rate, channels, frames, size, budget, PCM_WORKSPACE_BYTES,
                        staged=encoded.disk_fd and (not encoded.from_disk or codec == 'AAC'), allow_disk=allow_disk,
                        source_bit_depth=source_bit_depth, allow_s16=allow_s16,
                    )
                    pcm_size = prepared_size(rate, output_rate, channels, frames, sample_format)
                    try:
                        if disk != encoded.disk_fd:
                            encoded = self._move_prepared_source(source, encoded, current, disk, size, pcm_size)
                        check_current(current)
                        held = 0 if encoded.disk_fd else size
                        allowance = self._allowance(source.selection, foreground=True, held=held, prepared=True)
                        limit = allowance(pcm_size + PCM_WORKSPACE_BYTES) - PCM_WORKSPACE_BYTES
                    except (AudioCapacityError, OSError) as error:
                        if attempt == 2:
                            raise
                        if disk and not encoded.disk_fd and allow_disk:
                            allow_disk = False
                            LOG.info('TIDAL disk staging unavailable, trying RAM: %s', error)
                        elif isinstance(error, AudioCapacityError) and retry_ram:
                            retry_ram = False
                            LOG.info('TIDAL PCM RAM allowance changed before allocation, replanning: %s', error)
                        else:
                            raise
                        continue
                    pcm_frames = pcm_size // (channels * PREPARED_SAMPLE_BYTES[sample_format])
                    pcm = PreparedPcm(rate, output_rate, channels, pcm_frames, sample_format, source_bit_depth, codec)
                    prepared = (pcm, exact, limit)
                    break
            owned, encoded = encoded, None
            uri = self._prepare_pcm(owned, current, source, progress, prepared, cacheable=codec in ('FLAC', 'ALAC'))
            with self.state_lock:
                pcm = self.ready[uri].pcm
            return replace(source, uri=uri, pcm=pcm)
        except (AudioCapacityError, Cancelled) as error:
            if encoded is not None and self._retain_encoded(source, encoded, error):
                encoded = None
            raise
        finally:
            if encoded is not None:
                encoded.close()

    def _move_prepared_source(self, source, encoded, current, disk, size, pcm_size):
        if disk:
            replacement = None
            if encoded.from_disk and encoded.disk_identity is not None:
                with self.disk_io_lock:
                    check_current(current)
                    replacement = self.disk.load_into_ram(source, current, direct=True,
                                                         expected_identity=encoded.disk_identity)
            if replacement is None:
                # The retained RAM copy can outlive its original disk entry.
                replacement = self._copy_to_disk(encoded, current, anonymous=source.codec == 'AAC')
        else:
            allowance = self._allowance(source.selection, foreground=True, prepared=True)
            allowance(size + PCM_WORKSPACE_BYTES + pcm_size)
            # Keep the already-probed bytes even if the cache key now names another offer.
            replacement = Recording(os.memfd_create('srova-tidal-encoded', os.MFD_CLOEXEC),
                                    from_disk=encoded.from_disk, disk_identity=encoded.disk_identity)
            try:
                copy_audio(encoded.fd, replacement.fd, size, current)
                check_current(current)
                os.lseek(replacement.fd, 0, os.SEEK_SET)
            except BaseException:
                replacement.close()
                raise
        encoded.close()
        return replacement

    def _copy_to_disk(self, encoded, current, *, anonymous=False):
        staged = self.disk.stage(anonymous=anonymous)
        try:
            size = os.fstat(encoded.fd).st_size
            self.disk.allow_staged_bytes(staged, size, current)
            copy_audio(encoded.fd, staged.fd, size, current)
            check_current(current)
            if staged.staging_lock_fd is not None:
                os.ftruncate(staged.staging_lock_fd, size)
            return staged
        except BaseException:
            staged.close()
            raise

    def _stage_selected(self, backend, selection, current, pending):
        source, encoded = pending if pending else (self._shared_source(backend, selection, current), None)
        current = source.guarded(backend, current)
        progress = self._progress_callback(str(getattr(source.track, 'name', '') or ''), current)
        if encoded:
            LOG.info('TIDAL using prefetched track: track_id=%s', selection[0])
        else:
            with self.disk_io_lock:
                check_current(current)
                try:
                    request = self.preparation
                    direct = source.codec == 'AAC' or bool(
                        request and request.track_id == selection[0] and request.retired_output)
                    limit = self._allowance(selection, foreground=True)
                    encoded = self.disk.load_into_ram(source, current, prefetch_limit=limit,
                                                      selected=True, direct=direct)
                except AudioCapacityError:
                    encoded = self.disk.load_into_ram(source, current, direct=True)
        if encoded and encoded.from_disk:
            try:
                try:
                    audio = self._prepare_legacy_source(source, encoded, current, progress)
                except AudioCapacityError:
                    if encoded.disk_fd or encoded.disk_identity is None:
                        raise
                    # Reload only the same cache file. A newer offer can use the same key.
                    with self.disk_io_lock:
                        check_current(current)
                        original = self.disk.load_into_ram(source, current, direct=True,
                                                          expected_identity=encoded.disk_identity)
                    if not original:
                        raise
                    audio = self._prepare_legacy_source(source, original, current, progress)
                LOG.info('TIDAL disk cache hit: track_id=%s', selection[0])
                return audio
            except CachedAacOfferUnconfirmed:
                encoded = None
            except ValueError as error:
                self._discard_failed_cached_source(source, encoded, current, error)
                encoded = None
        if not encoded:
            check_current(current)
            encoded = self._pull_source(source, current, progress,
                                        self._allowance(selection, foreground=True, resume=True), selection)
        if encoded:
            return self._prepare_legacy_source(source, encoded, current, progress)
        raise ValueError('TIDAL audio format cannot be prepared in RAM')

    def _prepare_legacy_source(self, source, encoded, current, progress):
        try:
            source, _, codec = self._probe_selected_source(source, encoded, current, prepared=False)
        except BaseException:
            encoded.close()
            raise
        uri = self._prepare_pcm(encoded, current, source, progress, cacheable=codec in ('FLAC', 'ALAC'))
        return replace(source, uri=uri)

    def _wait_next(self, job, claim, current):
        try:
            while not job.finished.wait(.25):
                check_current(current)
            check_current(current)
        except Cancelled:
            with self.state_lock:
                if self.next_downloads.get(job.selection) is job and job.claim is claim:
                    job.claim = None
                    if job.selection not in self.window or job.selection not in self.lookahead:
                        self._retire_next_locked(job.selection)
            raise

    def _pull_source(self, source, current, progress, byte_limit, selection, **options):
        claim = getattr(self._session_worker, 'claim', None)
        if source.aac_once is not None:
            if (claim is None or not claim.selected() or not current() or not source.grant
                    or source.grant.revoked.is_set() or time.monotonic() >= source.grant.deadline):
                raise Cancelled('AAC selection expired')
        if notify := getattr(claim, 'note_activity', None):
            notify('download')
        transfer = getattr(claim, 'transfer', None)
        if transfer is not None:
            # Rust owns all transient storage including the retry prefix.
            # Never exclude a legacy partial or fall through to _pull.
            limit = self._allowance(selection, foreground=True, prepared=True,
                                    growing_bytes=transfer.growing_bytes)
            current.selected = claim.selected
            try:
                return transfer.fetch(source, current=current, limit=limit, progress=progress,
                                      selection=selection)
            except Exception as error:
                if ((source.grant and source.grant.revoked.is_set())
                        or not isinstance(error, (Cancelled, AudioCapacityError))):
                    self._forget_media(source.uri)
                if current():
                    progress('error', 0, 0)
                raise
        if source.aac_once is not None:
            raise Cancelled('AAC requires the sealed Rust transfer')
        if source.grant is not None:
            options['resume_scope'] = ((source.grant.scope, source.selection, source.codec, source.bit_depth,
                                        source.sample_rate, source.full_dash_flac)
                                       if source.grant.live() else None)
        return self._pull(source.uri, current, progress, byte_limit, selection, **options)

    def _pull(self, uri, current, progress, byte_limit=None, selection=None, *, spill=False, anonymous=False,
              first_data=None, resume_scope=()):
        check_current(current)
        if not uri:
            return None
        dash = uri if isinstance(uri, DashStream) else dash_stream(uri)
        direct = (dash is None and provider_url(uri)
                  and urlsplit(uri).path.lower().endswith(('.flac', '.mp4', '.m4a')))
        if not dash and not direct:
            return None
        if byte_limit is None and not spill:
            byte_limit = self._allowance(selection, foreground=True, resume=True)
        with self.download_lock:
            check_current(current)
            try:
                _media_expiry(dash or uri)
                notice = {'first_data': first_data} if first_data is not None else {}
                return self._download_encoded(uri, dash, current, progress, byte_limit, selection, spill, anonymous,
                                              resume_scope=resume_scope, **notice)
            except Exception as error:
                if not isinstance(error, (Cancelled, AudioCapacityError)):
                    self._forget_media(uri)
                if current():
                    progress('error', 0, 0)
                raise

    def _download_encoded(self, uri, dash, current, progress, byte_limit, selection, spill=False, anonymous=False,
                          *, first_data=None, resume_scope=()):
        with self.state_lock:
            partial = self.partials.pop(selection, None)
        if partial is not None and (resume_scope is None or partial.resume_scope != resume_scope):
            partial.encoded.close()
            partial = None
        if partial is None:
            partial = PartialDownload(Recording(os.memfd_create('srova-tidal-flac', os.MFD_CLOEXEC)),
                                      resume_scope=resume_scope)
        encoded = partial.encoded
        try:
            if byte_limit is None or getattr(self._session_worker, "claim", None) is not None:
                byte_limit = self._allowance(
                    selection, foreground=True, prepared=True,
                    growing_bytes=lambda: os.fstat(encoded.fd).st_size if not encoded.disk_fd else 0)
            with os.fdopen(os.dup(encoded.fd), 'r+b', buffering=0 if spill else -1) as destination:
                limit = (self._spill_download_limit(partial, destination, current, byte_limit, selection, anonymous)
                         if spill else byte_limit)
                notice = {'first_data': first_data} if first_data is not None else {}
                if dash:
                    self._write_dash(dash, current, destination, progress, limit, partial, spill=spill, **notice)
                else:
                    self._write_direct(uri, current, destination, progress, limit, partial, **notice)
            if encoded.staging_lock_fd is not None:
                os.ftruncate(encoded.staging_lock_fd, os.fstat(encoded.fd).st_size)
            header = os.pread(encoded.fd, 12, 0)
            if header[4:8] != b'ftyp' and (dash or not header.startswith(b'fLaC')):
                raise ValueError('Invalid TIDAL audio header')
            check_current(current)
            return encoded
        except (Cancelled, AudioCapacityError):
            with self.state_lock:
                size = os.fstat(encoded.fd).st_size
                retain = (resume_scope is not None and not encoded.disk_fd and selection in self.window
                          and size and (partial.fragments or partial.etag))
                if retain:
                    self.partials[selection] = partial
                    LOG.info('TIDAL partial retained: track_id=%s fragments=%d bytes=%d',
                             selection[0], partial.fragments, size)
            if not retain:
                encoded.close()
            raise
        except BaseException:
            encoded.close()
            raise

    def _spill_download_limit(self, partial, destination, current, ram_limit, selection, anonymous=False):
        encoded = partial.encoded
        disk_limit = 0
        checked_layout = False

        def allow(size, *, workspace=None):
            nonlocal checked_layout, disk_limit
            expected_size = max(size, partial.total)
            if not encoded.disk_fd:
                use_disk = False
                if partial.total and not checked_layout and destination.tell() >= 42:
                    checked_layout = True
                    shape = flac_shape(encoded.fd)
                    if shape is not None:
                        rate, channels, frames, _, source_bit_depth = shape
                        if rate in PREPARED_RATES and channels == 2 and frames:
                            budget = self._foreground_budget(selection, os.fstat(encoded.fd).st_size)
                            _, use_disk, _ = plan_prepared_pcm(
                                rate, channels, frames, expected_size, budget, PCM_WORKSPACE_BYTES,
                                source_bit_depth=source_bit_depth, allow_s16=self._allow_prepared_s16(source_bit_depth),
                            )
                try:
                    if not use_disk:
                        available = ram_limit(size + (workspace or 0))
                        return available - size if workspace is not None else None
                except AudioCapacityError:
                    pass
                check_current(current)
                staged = None
                try:
                    staged = self.disk.stage(anonymous=anonymous)
                    existing = os.fstat(encoded.fd).st_size
                    self.disk.allow_staged_bytes(staged, max(existing, expected_size), current)
                    copy_audio(encoded.fd, staged.fd, existing, current)
                except (AudioCapacityError, OSError) as error:
                    if staged is not None:
                        staged.close()
                    available = ram_limit(expected_size + (workspace or 0))
                    LOG.info('TIDAL disk staging unavailable, continuing download in RAM: %s', error)
                    return available - size if workspace is not None else None
                except BaseException:
                    if staged is not None:
                        staged.close()
                    raise
                try:
                    os.lseek(staged.fd, destination.tell(), os.SEEK_SET)
                    os.dup2(staged.fd, encoded.fd, inheritable=False)
                    os.dup2(staged.fd, destination.fileno(), inheritable=False)
                except BaseException:
                    staged.close()
                    raise
                encoded.disk_fd, encoded.temporary_path = True, staged.temporary_path
                encoded.staging_lock_fd = staged.staging_lock_fd
                os.close(staged.fd)
                disk_limit = max(existing, expected_size)
                LOG.info('TIDAL download staged on disk: track_id=%s reused_bytes=%d', selection[0], existing)
            if expected_size > disk_limit:
                self.disk.allow_staged_bytes(encoded, expected_size, current)
                disk_limit = expected_size
            if workspace is not None:
                return ram_limit(workspace)

        return allow

    def _write_direct(self, uri, current, destination, progress, byte_limit, partial, *, first_data=None):
        identity = ('direct', sha256(uri.encode()).digest())
        size = destination.seek(0, os.SEEK_END)
        match = partial.identity == identity and partial.etag and 0 < size <= partial.total
        complete = match and size == partial.total
        resume = match and not complete
        headers = {}
        if complete:
            headers = {'If-None-Match': partial.etag}
        elif resume:
            headers = {'Range': f'bytes={size}-', 'If-Range': partial.etag}
        check_current(current)
        try:
            response = urlopen(Request(uri, headers=headers), timeout=8)
        except HTTPError as error:
            if complete and error.code == 304:
                response = error
            elif resume and error.code == 416:
                error.close()
                check_current(current)
                _media_expiry(uri)
                response = urlopen(Request(uri), timeout=8)
            else:
                raise
        with response:
            check_current(current)
            if not provider_url(response.geturl()):
                raise ValueError('Unexpected TIDAL audio host')
            if complete and response.status == 304:
                if response.geturl() != uri or response.headers.get('ETag') != partial.etag:
                    raise ValueError('Invalid TIDAL audio validator')
                byte_limit(size)
                progress('download', size, size)
                return
            if resume and response.status == 206:
                expected = f'bytes {size}-{partial.total - 1}/{partial.total}'
                if (response.geturl() != uri or response.headers.get('Content-Range') != expected or
                        response.headers.get('ETag') != partial.etag):
                    raise ValueError('Invalid TIDAL audio byte range')
                LOG.info('TIDAL direct download resumed at byte %d', size)
            elif response.status == 200:
                destination.seek(0)
                destination.truncate()
                size = 0
                partial.identity, partial.fragments = identity, 0
                partial.total = int(response.headers.get('Content-Length') or 0)
                tag = response.headers.get('ETag') or ''
                partial.etag = tag if response.geturl() == uri and re.fullmatch(r'"[^"]*"', tag) else ''
            else:
                raise ValueError('Unexpected TIDAL audio response')
            byte_limit(partial.total)
            progress('download', size, partial.total)
            def write_chunk(block):
                nonlocal first_data
                check_current(current)
                byte_limit(destination.tell() + len(block))
                destination.write(block)
                if first_data is not None:
                    first_data()
                    first_data = None
                progress('download', destination.tell(), partial.total)
            read_body(response, current, sys.maxsize, write_chunk)
            if partial.total and destination.tell() != partial.total:
                raise ConnectionError('Incomplete TIDAL audio response')

    def _prepare_pcm(self, encoded, current, source, progress, prepared=None, *, cacheable=False, quiet_stage=None,
                     verified_frames=None):
        try:
            check_current(current)
            if self.ram_daily and (prepared is None or encoded.disk_fd or cacheable):
                raise ValueError('RAM daily playback requires staged native PCM conversion')
            progress('pcm', 0, 0)
            pcm_fd = os.memfd_create('srova-tidal-pcm', os.MFD_CLOEXEC | os.MFD_ALLOW_SEALING)
            recording = Recording(pcm_fd)
            try:
                duration = int(getattr(source.track, 'duration', 0) or 0)
                if prepared is None:
                    held = 0 if encoded.disk_fd else os.fstat(encoded.fd).st_size
                    allowance = self._allowance(source.selection, foreground=True, held=held)
                    pcm_size = self._decode_legacy_pcm(encoded.fd, pcm_fd, duration, current, allowance)
                else:
                    pcm, exact, limit = prepared
                    expected = pcm.frames * pcm.frame_bytes
                    options = {}
                    started = False
                    if self.ram_daily:
                        from tidal_ram_start import record_phase

                        def before_decode():
                            nonlocal started
                            started = True
                            record_phase('decode_start', source.selection[0])

                        options.update(before_decode=before_decode, source_codec=pcm.source_codec)
                    try:
                        pcm_size = None
                        cache_copy = source.full_dash_flac and encoded.disk_identity is not None
                        if (self.ram_daily and pcm.source_codec == 'AAC' and source.codec == 'AAC'
                                and getattr(self._session_worker, 'claim', None) is not None):
                            pcm_size = _session_aac_worker(encoded.fd, current, output=pcm_fd, pcm=pcm,
                                                           limit=limit, before_decode=before_decode)
                        elif (self.ram_daily and pcm.source_codec == 'FLAC' and (not encoded.from_disk or cache_copy)
                                and getattr(self._session_worker, 'claim', None) is not None
                                and os.environ.get('SROVA_SESSION_FLAC_GST') == '1'):
                            pcm_size = _session_flac_decode(encoded.fd, pcm_fd, current, pcm, exact, limit, before_decode)
                        if pcm_size is None:
                            pcm_size = decode_in_worker(
                                encoded.fd, pcm_fd, 0, current, limit, (pcm.source_rate, pcm.rate, pcm.channels),
                                sample_format=pcm.sample_format, source_bit_depth=pcm.source_bit_depth, **options)
                    except AudioCapacityError as error:
                        # Older workers return exit 75 even on malformed media
                        # at RLIMIT_FSIZE. Only admission checks know the budget.
                        if getattr(self._session_worker, "claim", None) is not None:
                            raise ValueError("Prepared PCM exceeds its frame bound") from error
                        raise
                    finally:
                        if started:
                            record_phase('decode_end', source.selection[0])
                    pcm_frames, remainder = divmod(pcm_size, pcm.frame_bytes)
                    frame_slack = 0 if pcm.source_rate == pcm.rate else pcm.frame_bytes
                    if (not pcm_frames or remainder or (self.ram_daily and pcm_size > limit) or
                            (verified_frames is not None and pcm_frames != verified_frames) or
                            (exact and abs(pcm_size - expected) > frame_slack)):
                        raise ValueError('Decoded TIDAL PCM does not match the expected frame count')
                    recording.pcm = replace(pcm, frames=pcm_frames)
                check_current(current)
                fcntl.fcntl(pcm_fd, fcntl.F_ADD_SEALS,
                            fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
                if self.ram_daily:
                    record_phase('pcm_sealed', source.selection[0])
                    if quiet_stage is not None:
                        quiet_stage.validated = True
                if cacheable:
                    with self.disk_io_lock:
                        check_current(current)
                        self.disk.save(source, encoded, current)
                check_current(current)
                with self.state_lock:
                    self.ready[recording.uri] = recording
            except BaseException:
                recording.close()
                raise
            LOG.info('TIDAL RAM PCM ready: downloaded=%d pcm_bytes=%d', os.fstat(encoded.fd).st_size, pcm_size)
            if recording.pcm:
                pcm = recording.pcm
                LOG.info('TIDAL prepared PCM ready: track_id=%s input=%s source_rate=%d output_rate=%d '
                         'frames=%d pcm_bytes=%d sample_format=%s source_bit_depth=%s effective_bit_depth=%s bits_lost=%s',
                         source.selection[0], 'disk' if encoded.disk_fd else 'ram',
                         pcm.source_rate, pcm.rate, pcm.frames, pcm_size, pcm.sample_format,
                         pcm.source_bit_depth, pcm.effective_bit_depth, pcm.bits_lost)
            return recording.uri
        except (Cancelled, AudioCapacityError) as error:
            if self._retain_encoded(source, encoded, error):
                encoded = None
            raise
        finally:
            if encoded:
                encoded.close()

    def _retain_encoded(self, source, encoded, error):
        with self.state_lock:
            # A retry in this window is a different consumer, even for the same track.
            if source.grant is not None and not source.grant.live():
                return False
            key = source.selection
            retain = not encoded.disk_fd and (not encoded.from_disk or isinstance(error, Cancelled))
            if source.codec == 'AAC' or not retain or key not in self.window or key in self.next_downloads:
                return False
            job = NextDownload(key, source=source, encoded=encoded)
            job.finished.set()
            self.next_downloads[key] = job
            return True

    @staticmethod
    def _decode_legacy_pcm(encoded_fd, pcm_fd, duration, current, allowance):
        limit = min(MAX_WAV_BYTES, allowance(0))
        try:
            return decode_in_worker(encoded_fd, pcm_fd, duration, current, limit)
        except AudioCapacityError as error:
            # The worker may know the PCM width and duration even when the caller does not.
            check_current(current)
            if error.required and error.required > MAX_WAV_BYTES:
                raise
            expanded = min(MAX_WAV_BYTES, allowance(error.required))
            if expanded <= limit:
                raise
            os.ftruncate(pcm_fd, 0)
            return decode_in_worker(encoded_fd, pcm_fd, duration, current, expanded)

    def _write_dash(self, dash, current, destination, progress, byte_limit, partial, *, spill=False, first_data=None):
        def admit(assembled, workspace):
            if spill:
                return byte_limit(assembled, workspace=workspace)
            return byte_limit(assembled + workspace) - assembled

        # Capture the claim here, before dispatching to fragment threads.
        single = self._single_session_transfer(dash)

        def fetch(url, limit):
            check_current(current)
            if single:
                return read_part(url, current, limit, 1)
            if limit == MAX_PART_BYTES:
                return read_part(url, current)
            return read_part(url, current, limit)

        def recover_limit(error, assembled):
            peak = 2 * error.required
            if spill and not partial.encoded.disk_fd:
                room = admit(assembled, peak)
                if partial.encoded.disk_fd:
                    return min(MAX_PART_BYTES, room // 2)
            if not partial.encoded.disk_fd:
                peak += assembled
            raise AudioCapacityError('TIDAL fragment and its assembled prefix exceed available RAM', peak) from error

        identity = ('dash', sha256(dash.initialization.encode()).digest(), sha256(dash.media_template.encode()).digest(),
                    dash.start, dash.count, dash.timeline)
        revalidate = bool(partial.fragments)
        if partial.identity != identity:
            partial.fragments = partial.total = 0
        progress('download', partial.fragments, dash.count)
        size = destination.seek(0, os.SEEK_END)
        if not partial.fragments:
            destination.seek(0)
            destination.truncate()
            size = 0
        initial_limit = min(MAX_PART_BYTES, admit(size, 2) // 2)
        with dash.initial.lock:
            initial = None if revalidate else dash.initial.data
            dash.initial.data = None
        try:
            if initial is None or len(initial) > initial_limit:
                initial = fetch(dash.initialization, initial_limit)
        except AudioCapacityError as error:
            initial_limit = recover_limit(error, size)
            initial = fetch(dash.initialization, initial_limit)
        check_current(current)
        if not partial.fragments or os.pread(destination.fileno(), len(initial), 0) != initial:
            destination.seek(0)
            destination.truncate()
            admit(len(initial), initial_limit)
            destination.write(initial)
            partial.identity, partial.fragments, partial.etag = identity, 0, ''
            size = len(initial)
        del initial
        LOG.info('TIDAL RAM cache downloading %d fragments from %d', dash.count, partial.fragments)
        progress('download', partial.fragments, dash.count)
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            pending = {}
            first = partial.fragments
            following = first
            for index in range(first, dash.count):
                check_current(current)
                # Each pending response retains one bounded allocation. Keep
                # room for copying the head into the assembled RAM file too.
                reserved = sum(item[1] for item in pending.values())
                room = admit(size, reserved if pending else 2)
                while following < dash.count and len(pending) < WORKERS:
                    check_current(current)
                    if pending and reserved + 2 * MAX_PART_BYTES > room:
                        break
                    limit = min(MAX_PART_BYTES, (room - reserved) // 2)
                    media = dash.media_template.replace('$Number$', str(dash.start + following))
                    pending[following] = (pool.submit(fetch, media, limit), limit, media)
                    reserved += limit
                    following += 1
                future, limit, media = pending.pop(index)
                try:
                    data = future.result()
                except AudioCapacityError as error:
                    reserved -= limit
                    limit = recover_limit(error, size)
                    data = fetch(media, limit)
                    reserved += limit
                check_current(current)
                new_size = size + len(data)
                admit(new_size, reserved)
                destination.write(data)
                if first_data is not None:
                    first_data()
                    first_data = None
                del data, future
                size = new_size
                partial.fragments = index + 1
                progress('download', partial.fragments, dash.count)
                if index + 1 < dash.count and (index + 1) % max(1, dash.count // 4) == 0:
                    LOG.info('TIDAL RAM cache progress: %d/%d fragments', index + 1, dash.count)
        return size

    def begin_preparation(self, index, track_id, defer_queue_index=False, only_if_idle=False, *,
                          replace_request=None, replace_failure=None, skipped_track_ids=None, only_if_network_wait=False,
                          cached_prepared=None, replacement=None, expected_selection=None):
        with self.state_lock:
            if expected_selection is not None and self.selection_state != expected_selection:
                return None
            if only_if_idle and (self.preparation or self.pending_selection is not None):
                return None
            if replace_request is not None and self.preparation is not replace_request:
                return None
            if replace_failure is not None and self.failed_handoff is not replace_failure:
                return None
            if isinstance(replacement, _SingleUseReplacement) and not replacement.can_bind(self, track_id):
                raise Cancelled('TIDAL replacement already bound or changed')
            network_wait_generation = self.preparation.network_wait_generation if self.preparation else None
            self._cancel_preparation_locked()
            self.failed_track = None
            self.failed_handoff = None
            if only_if_network_wait and network_wait_generation is None:
                return None
            self.prefetch_budget = None
            self.preparation = Preparation(
                index, str(track_id), defer_queue_index,
                autoplay=replace_request.autoplay if replace_request is not None else True,
                skipped_track_ids=skipped_track_ids,
                network_wait_generation=network_wait_generation,
                cached_prepared=cached_prepared,
            )
            if isinstance(replacement, _SingleUseReplacement):
                replacement.owner = ref(self.preparation)
                self.preparation.replacement = replacement
            return self.preparation

    def note_queue_issue(self, request, notice, *, capacity):
        with self.state_lock:
            if self.preparation is not request:
                return False
            if capacity:
                self.capacity_notice = notice
            else:
                self.unavailable_notice = notice
            return True

    def protects_playback_from_offline_probe(self, track_id):
        with self.state_lock:
            return self.preparation is not None or (
                self.active_audio is not None and self.active_audio.selection[0] == str(track_id)
            )

    @property
    def selection_state(self):
        return self.selection_generation, self.active_prepared_generation

    def reserve_selection_locked(self):
        # Legacy queue only. Relinquish any older preparation before SDK I/O.
        self._cancel_preparation_locked()
        self.pending_selection = self.selection_generation
        return self.pending_selection

    def _cancel_preparation_locked(self):
        self.selection_generation += 1
        self.pending_selection = None
        self.parked_selection_commit = None
        previous, self.preparation = self.preparation, None
        if previous:
            previous.network_retry = None
            previous.replacement = None
        if previous and previous.parked:
            _, uri = previous.parked
            unused = self.ready.pop(uri, None)
            if unused:
                unused.close()

    def cancel_preparation(self):
        with self.state_lock:
            self._cancel_preparation_locked()
            self.failed_track = None

    def set_preparation_intent(self, autoplay, schedule):
        with self.state_lock:
            request = self.preparation
            if not request:
                return None
            if self.starting:
                # Repeated Play acknowledges the already claimed parked start.
                # Falling through would issue a second native Play.
                return request if autoplay and request.autoplay and request.parked_prepared else None
            request.autoplay = autoplay
            if self.ram_daily and not autoplay:
                self._cancel_lookahead_locked()
            parked = request.parked if autoplay else None
            retry = self._take_network_retry_locked() if autoplay else None
        if parked:
            schedule(self.resume_preparation, request)
        if retry:
            schedule(retry)
        return request

    def _take_network_retry_locked(self):
        request = self.preparation
        if not request:
            return None
        retry, request.network_retry = request.network_retry, None
        return retry

    def wait_for_network(self, request, generation, retry, schedule):
        with self.state_lock:
            if self.preparation is not request:
                return False
            # Keep the outage context even after a reconnect queues this retry.
            request.network_wait_generation = generation
            if generation == self.network_generation:
                request.network_retry = retry
                return False
        schedule(retry)
        return False

    def network_restored(self, schedule):
        with self.state_lock:
            self.network_generation += 1
            retry = self._take_network_retry_locked()
        if retry:
            schedule(retry)
        return retry is not None

    def resume_preparation(self, request):
        with self.state_lock:
            if self.preparation is not request or not request.parked or not request.autoplay:
                return False
            callback, uri = request.parked
            request.parked = None
        return self.complete(callback, uri, request)

    def retire_paused_output(self, player, request):
        # Called on the player's main loop after the selected track exhausted cheaper choices.
        with self.state_lock:
            outgoing = self.active
            if (self.preparation is not request or not outgoing or not self.active_audio
                    or self.active_audio.selection[0] == request.track_id
                    or not 0 < request.shortfall <= os.fstat(outgoing.fd).st_size):
                return False
        if player.is_playing():
            return False
        try:
            player.stop()
        except Exception as error:
            LOG.warning('Could not retire paused TIDAL output: %s', error)
            return False
        if getattr(player, 'output_error', None):
            return False
        with self.state_lock:
            if self.active is not outgoing:
                return False
            LOG.info('TIDAL RAM reclaimed stopped output: track_id=%s bytes=%d',
                     self.active_audio.selection[0], os.fstat(outgoing.fd).st_size)
            self.active = self.active_audio = None
            self.active_prepared_generation = None
            outgoing.close()
            request.capacity_error, request.shortfall = False, 0
            request.retired_output = True
        return self.preparation is request

    def complete(self, callback, uri, request, cancelled=False, retry=None, *, audio=None, session=None):
        if request.capacity_error and retry and retry():
            return False
        with self.state_lock:
            if self.preparation is not request:
                unused = self.ready.pop(uri, None)
                if unused:
                    unused.close()
                return False
            if uri and not request.autoplay:
                request.parked = (callback, uri)
                if audio and audio.pcm:
                    recording = self.ready.get(uri) or self._resident_recording_locked(audio)
                    if recording is not None:
                        identity = self._verified_prepared_identity(audio, recording)
                        request.parked_prepared = CachedPrepared(session, audio, recording, identity)
                return False
            self.starting = True
        try:
            return callback()
        finally:
            with self.state_lock:
                self.starting = False
                if self.preparation is request:
                    if not uri and not cancelled:
                        self.failed_track = request.track_id
                        self.capacity_failed = request.capacity_error
                    self.preparation = None
                unused = self.ready.pop(uri, None)
            if unused:
                unused.close()

    def publish_preparation(self, request, publication_lock, publish, *, failed=False, output_failure=None):
        """Settle a current request and publish its queue cursor together."""
        with self.state_lock, publication_lock:
            if self.preparation is not request or not publish():
                return False
            if failed:
                self.failed_track = request.track_id
                self.capacity_failed = request.capacity_error
            self.failed_handoff = output_failure
            self.preparation = None
            return True

    def load(self, player, uri, audio=None, *, prepared_request=None, backend=None, renewal=None):
        generation = None

        def reject_stale_locked():
            if (audio is None or audio.authorized_for_replay(backend, renewal)
                    or (audio.uri == uri and self.session_resident_locked(backend, audio, None, renewal))):
                return False
            unused = self.ready.pop(uri, None) if audio.uri == uri else None
            if unused:
                unused.close()
            return True

        if audio is not None and audio.pcm is not None:
            pcm = audio.pcm
            with self.state_lock:
                if prepared_request is not None:
                    proof = prepared_request.cached_prepared or prepared_request.parked_prepared
                    if audio is not proof.audio or not self._prepared_request_current_locked(backend, prepared_request):
                        raise CachedPreparedUnavailable()
                    recording = proof.recording
                else:
                    if reject_stale_locked():
                        return False
                    recording = self.ready.get(uri)
                    if recording is None:
                        recording = next((item for item in (self.active, self.previous) if item and item.uri == uri), None)
                if recording is None or recording.pcm != pcm:
                    return False
                if pcm.sample_format == 'S32LE':
                    result = player.load_prepared_pcm(recording.fd, pcm.rate, pcm.channels, pcm.frames)
                else:
                    result = player.load_prepared_pcm(recording.fd, pcm.rate, pcm.channels, pcm.frames,
                                                      sample_format=pcm.sample_format)
                generation = getattr(player, "prepared_generation", None)
        else:
            with self.state_lock:
                if reject_stale_locked():
                    return False
            result = player.load(uri)
        if result is False or getattr(player, 'output_error', None):
            return result
        with self.state_lock:
            self.active_prepared_generation = generation
            self.active_transport_id = None
            if isinstance(generation, int):
                set_context = getattr(player, "set_prepared_output_context", None)
                if callable(set_context):
                    set_context(generation, str(audio.selection[0]), str(getattr(audio.track, "name", "") or ""))
            if audio is None:
                self.prefetch_selector = self.prefetch_backend = None
                self.encoded_sizes.clear()
                self.prefetch_budget = None
                self._set_window_locked(set())
                for selection in list(self.next_downloads):
                    self._retire_next_locked(selection)
            if self.active and self.active.uri == uri:
                return result
            if audio and self.previous and self.previous.uri == uri:
                self.active, self.previous = self.previous, self.active
                self.active_audio, self.previous_audio = self.previous_audio, self.active_audio
                return result
            if self.previous:
                self.previous.close()
            recording = self.ready.pop(uri, None)
            if self.active and not recording:
                self.active.close()
            self.previous = self.active if recording else None
            self.previous_audio = self.active_audio if recording else None
            self.active = recording
            self.active_audio = audio if recording else None
        return result

    def close(self):
        if self.ram_daily:
            self.cancel_lookahead()
            with self.resolution_lock, self.staging_lock:
                self.flush_quiet_cache()
        with self._source_lock:
            self._source_flights.clear()
            self._sources.clear()
        with self.state_lock:
            self.prefetch_selector = self.prefetch_backend = None
            self.encoded_sizes.clear()
            self.prefetch_budget = None
            self._set_window_locked(set())
            for selection in list(self.next_downloads):
                self._retire_next_locked(selection)
            recordings = list(self.ready.values())
            self.ready.clear()
            if self.active:
                recordings.append(self.active)
                self.active = None
            if self.previous:
                recordings.append(self.previous)
                self.previous = None
            self.active_audio = self.previous_audio = None
            self.active_prepared_generation = None
        for item in recordings:
            item.close()

if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--decode-pcm', nargs=4, type=int,
                      metavar=('ENCODED_FD', 'PCM_FD', 'DURATION', 'BYTE_LIMIT'))
    mode.add_argument('--probe-pcm', type=int, metavar='ENCODED_FD')
    parser.add_argument('--probe-codec', action='store_true')
    parser.add_argument('--prepared-pcm', nargs=3, type=int, metavar=('SOURCE_RATE', 'RATE', 'CHANNELS'))
    parser.add_argument('--prepared-sample-format', choices=PREPARED_SAMPLE_BYTES, default='S32LE')
    parser.add_argument('--prepared-source-bit-depth', type=int)
    parser.add_argument('--start-fd', type=int)
    parser.add_argument('--source-codec')
    args = parser.parse_args()
    os.nice(10)
    try:
        if args.probe_pcm is not None:
            print(json.dumps(probe_pcm(args.probe_pcm, include_codec=args.probe_codec)))
        else:
            decode_to_pcm(*args.decode_pcm, lambda: True, args.prepared_pcm,
                          sample_format=args.prepared_sample_format, source_bit_depth=args.prepared_source_bit_depth,
                          start_fd=args.start_fd, source_codec=args.source_codec)
    except AudioCapacityError as error:
        print(error.required or 0)
        sys.exit(75)
