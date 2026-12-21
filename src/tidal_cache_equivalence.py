"""Keep FLAC equivalence evidence separate from playback authorization and cache I/O."""

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import struct
from tempfile import NamedTemporaryFile
from threading import Lock


FMP4_INIT_LIMIT = 128 * 1024
_VERSION = 1
_ISRC = re.compile(r"[A-Z]{2}[A-Z0-9]{3}[0-9]{7}")
_DASHED_ISRC = re.compile(r"[A-Z]{2}-[A-Z0-9]{3}-[0-9]{2}-[0-9]{5}")
_TRACK_ID = re.compile(r"[1-9][0-9]*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MD5 = re.compile(r"[0-9a-f]{32}")


@dataclass(frozen=True)
class FlacInitIdentity:
    sample_rate: int
    bit_depth: int
    channels: int
    frames: int
    pcm_md5: str
    init_sha256: str

    @property
    def shape(self):
        return self.sample_rate, self.bit_depth


@dataclass(frozen=True)
class CacheEquivalent:
    cache_key: str
    track_id: str
    isrc: str
    identity: FlacInitIdentity

    def matches_isrc(self, isrc):
        return self.isrc == _normalize_isrc(isrc)


def _valid_geometry(identity):
    return (isinstance(identity, FlacInitIdentity)
            and all(type(item) is int for item in (
                identity.sample_rate, identity.bit_depth, identity.channels, identity.frames,
            ))
            and 0 < identity.sample_rate < (1 << 20)
            and identity.bit_depth in (16, 24) and identity.channels == 2
            and 0 < identity.frames < (1 << 36))


def _valid_identity(identity):
    return (_valid_geometry(identity)
            and isinstance(identity.pcm_md5, str) and _MD5.fullmatch(identity.pcm_md5)
            and identity.pcm_md5 != "0" * 32
            and isinstance(identity.init_sha256, str) and _SHA256.fullmatch(identity.init_sha256)
            and identity.init_sha256 != "0" * 64)


def _normalize_isrc(isrc):
    if not isinstance(isrc, str):
        return None
    isrc = isrc.strip().upper()
    if _DASHED_ISRC.fullmatch(isrc):
        isrc = isrc.replace("-", "")
    return isrc if _ISRC.fullmatch(isrc) else None


def _box(data, offset, end):
    if end - offset < 8:
        raise ValueError("Short ISO BMFF box header")
    size, kind = struct.unpack_from(">I4s", data, offset)
    header = 8
    if size == 1:
        if end - offset < 16:
            raise ValueError("Short ISO BMFF extended box header")
        size, = struct.unpack_from(">Q", data, offset + 8)
        header = 16
    if size < header or offset + size > end:
        raise ValueError("Invalid ISO BMFF box size")
    return kind, offset + header, offset + size


def _only_box(data, start, end, kind):
    match = None
    while start < end:
        found_kind, payload, stop = _box(data, start, end)
        if found_kind == kind:
            if match is not None:
                raise ValueError("Ambiguous ISO BMFF box")
            match = payload, stop
        start = stop
    if match is None:
        raise ValueError("Missing ISO BMFF box")
    return match


def _streaminfo(data, start, end):
    if end - start < 42 or data[start:start + 4] != bytes(4):
        raise ValueError("Invalid dfLa FullBox")
    if data[start + 4] & 0x7f or data[start + 5:start + 8] != b"\0\0\x22":
        raise ValueError("Missing FLAC STREAMINFO")
    minimum, maximum = struct.unpack_from(">HH", data, start + 8)
    if not 16 <= minimum <= maximum:
        raise ValueError("Invalid FLAC block sizes")
    metadata = start + 4
    first = True
    while True:
        if end - metadata < 4:
            raise ValueError("Truncated FLAC metadata")
        kind = data[metadata] & 0x7f
        if kind == 127 or (not first and kind == 0):
            raise ValueError("Invalid FLAC metadata type")
        size = int.from_bytes(data[metadata + 1:metadata + 4], "big")
        stop = metadata + 4 + size
        if data[metadata] & 0x80:
            if stop != end:
                raise ValueError("Invalid FLAC metadata size")
            break
        metadata = stop
        first = False
    packed, = struct.unpack_from(">Q", data, start + 18)
    return dict(sample_rate=packed >> 44, channels=((packed >> 41) & 7) + 1,
                bit_depth=((packed >> 36) & 31) + 1, frames=packed & ((1 << 36) - 1),
                pcm_md5=data[start + 26:start + 42].hex())


def _children(buf):
    pos = 0
    while pos < len(buf):
        kind, start, pos = _box(buf, pos, len(buf))
        yield kind, buf[start:pos]


def _single(buf, kind):
    start, end = _only_box(buf, 0, len(buf), kind)
    return buf[start:end]


def _time_field(buf, offset):
    if buf[0] not in (0, 1):
        raise ValueError("Unsupported time version")
    return struct.unpack_from(">Q" if buf[0] else ">I", buf, offset)[0]


def _fragment_end(moof, track_id, default, ticks):
    traf = _single(moof, b"traf")
    tfhd, tfdt = _single(traf, b"tfhd"), _single(traf, b"tfdt")
    flags, track = struct.unpack_from(">II", tfhd)
    if track != track_id or flags & ~0x2003b or _time_field(tfdt, 4) != ticks:
        raise ValueError("Discontinuous FLAC timeline")
    if flags & 8:
        offset = 8 + (8 if flags & 1 else 0) + (4 if flags & 2 else 0)
        default, = struct.unpack_from(">I", tfhd, offset)
    start = ticks
    for kind, run in _children(traf):
        if kind != b"trun":
            continue
        flags, count = struct.unpack_from(">II", run)
        # A composition offset, if present, must be zero for every packet.
        offset = 8 + 4 * (flags & 5).bit_count()
        stride = 4 * (flags & 0xf00).bit_count()
        if flags & ~0x1000f05 or not count or len(run) != offset + count * stride:
            raise ValueError("Ambiguous FLAC sample run")
        if flags & 0x800 and any(struct.unpack_from(">I", run, i)[0]
                                 for i in range(offset + stride - 4, len(run), stride)):
            raise ValueError("Shifted FLAC presentation time")
        if flags & 0x100:
            for pos in range(offset, len(run), stride):
                duration, = struct.unpack_from(">I", run, pos)
                if not duration:
                    raise ValueError("Missing sample duration")
                ticks += duration
        elif default:
            ticks += count * default
        else:
            raise ValueError("Missing default duration")
    if ticks == start:
        raise ValueError("Empty fragment")
    return ticks


def _payload_size(moof, moof_size, description):
    """One self-contained run, whose bytes immediately follow the moof."""
    traf = _single(moof, b"traf")
    tfhd, run = _single(traf, b"tfhd"), _single(traf, b"trun")
    flags, = struct.unpack_from(">I", tfhd)
    if flags & 2:
        description, = struct.unpack_from(">I", tfhd, 8)
    if (flags not in (0x2002a, 0x20038) or description != 1
            or len(tfhd) != 20
            or any(k not in (b"tfhd", b"tfdt", b"trun") for k, _ in _children(traf))):
        raise ValueError("Unsupported FLAC fragment layout")
    default = struct.unpack_from(">I", tfhd, 12)[0] if flags == 0x20038 else 0
    flags, count, offset = struct.unpack_from(">III", run)
    if flags not in (1, 0x101, 0x201, 0x301) or offset != moof_size + 8 or not count:
        raise ValueError("Invalid FLAC packet offset")
    if not flags & 0x200:
        if not 8 < default <= 1 << 20:
            raise ValueError("Invalid default FLAC packet size")
        return count * default, default
    stride = 8 if flags == 0x301 else 4
    total = 0
    for pos in range(8 + stride, len(run), stride):
        size, = struct.unpack_from(">I", run, pos)
        if not 8 < size <= 1 << 20:
            raise ValueError("Invalid FLAC packet size")
        total += size
    return total, size


def full_flac_timeline(fd, prefix, identity, *, payloads=None):
    """Allow a rounding correction only for an unedited, complete movie.

    The caller already verified one clear FLAC track and a sealed input.
    Skip media by box size. Unknown layouts keep the original segment stop.
    """
    rate, frames = identity.sample_rate, identity.frames
    if payloads is None and frames * 1_000_000_000 % rate == 0:
        return False
    try:
        _, _, pos = _box(prefix, 0, len(prefix))
        _, start, pos = _box(prefix, pos, len(prefix))
        movie = memoryview(prefix)[start:pos]
        track = _single(movie, b"trak")
        if any(kind == b"edts" for kind, _ in _children(track)):
            return False
        mvhd, tkhd = _single(movie, b"mvhd"), _single(track, b"tkhd")
        mdhd = _single(_single(track, b"mdia"), b"mdhd")
        scale, = struct.unpack_from(">I", mvhd, 12 + 8 * mvhd[0])
        track_id, = struct.unpack_from(">I", tkhd, 12 + 8 * tkhd[0])
        timescale, = struct.unpack_from(">I", mdhd, 12 + 8 * mdhd[0])
        if not scale or timescale != rate or _time_field(mdhd, 16 + 8 * mdhd[0]) not in (0, frames):
            return False
        mvex = _single(movie, b"mvex")
        lengths = [_time_field(mvhd, 16 + 8 * mvhd[0])]
        lengths.extend(_time_field(box, 4) for kind, box in _children(mvex) if kind == b"mehd")
        if len(lengths) > 2 or not any(lengths):
            return False
        lengths.append(_time_field(tkhd, 20 + 8 * tkhd[0]))
        if any(n and n * rate != frames * scale for n in lengths):
            return False
        trex = _single(mvex, b"trex")
        owner, description, default = struct.unpack_from(">III", trex, 4)
        if not track_id or owner != track_id:
            return False
        extent, ticks, budget = os.fstat(fd).st_size, 0, 1 << 20
        awaiting_payload = False
        for _ in range(4096):
            if pos == extent:
                return not awaiting_payload and ticks == frames
            size, kind = struct.unpack(">I4s", os.pread(fd, 8, pos))
            if size < 8 or pos + size > extent:
                return False
            if kind == b"moof":
                budget -= size
                if budget < 0 or awaiting_payload:
                    return False
                awaiting_payload = True
                moof = os.pread(fd, size - 8, pos + 8)
                ticks = _fragment_end(memoryview(moof), track_id, default, ticks)
                if payloads is not None:
                    count, tail = _payload_size(memoryview(moof), size, description)
                    payloads.append((pos + size + 8, count, tail))
                if ticks > frames:
                    return False
            elif kind == b"mdat":
                if not awaiting_payload or size == 8:
                    return False
                if payloads is not None and payloads[-1][:2] != (pos + 8, size - 8):
                    return False
                awaiting_payload = False
            elif kind not in (b"styp", b"sidx", b"emsg", b"prft", b"free", b"mfra"):
                return False
            pos += size
    except (OSError, IndexError, ValueError, struct.error):
        return False
    return False


def _parse_flac_init(prefix, *, streaminfo=None):
    """Read evidence from a clear stereo FLAC fMP4 init or the prefix of a cached file."""
    data = memoryview(prefix)[:FMP4_INIT_LIMIT]
    try:
        kind, start, stop = _box(data, 0, len(data))
        if kind != b"ftyp" or stop - start < 8 or (stop - start) % 4:
            return None
        kind, moov, init_end = _box(data, stop, len(data))
        if kind != b"moov":
            return None
        if init_end < len(data):
            if data[init_end + 4:init_end + 8] not in (b"moof", b"styp"):
                return None
        start, end = _only_box(data, moov, init_end, b"trak")
        start, end = _only_box(data, start, end, b"mdia")
        handler, handler_end = _only_box(data, start, end, b"hdlr")
        if handler_end - handler < 24 or data[handler:handler + 4] != bytes(4):
            return None
        if data[handler + 8:handler + 12] != b"soun":
            return None
        for kind in (b"minf", b"stbl", b"stsd"):
            start, end = _only_box(data, start, end, kind)
        if end - start < 8 or struct.unpack_from(">II", data, start) != (0, 1):
            return None
        kind, sample_entry, entry_end = _box(data, start + 8, end)
        if kind != b"fLaC" or entry_end != end or end - sample_entry < 28:
            return None
        if data[sample_entry + 8:sample_entry + 16] != bytes(8):
            return None
        start, end = _only_box(data, sample_entry + 28, end, b"dfLa")
        identity = FlacInitIdentity(init_sha256=hashlib.sha256(data[:init_end]).hexdigest(),
                                    **_streaminfo(data, start, end))
        if streaminfo is not None and _valid_identity(identity):
            streaminfo.extend(data[start + 8:start + 42])
    except (ValueError, struct.error):
        return None
    return identity


def flac_init_identity(prefix, *, streaminfo=None):
    identity = _parse_flac_init(prefix, streaminfo=streaminfo)
    return identity if _valid_identity(identity) else None


def flac_init_constraints(prefix):
    """A missing MD5 prevents equivalence but leaves the PCM frame count intact."""
    info = _parse_flac_init(prefix)
    if not _valid_geometry(info):
        return None, None, None
    return info.shape, info.frames, info if _valid_identity(info) else None


class TidalCacheEquivalence:
    """Playback can consult this index from RAM. Load and save only in a prep window."""

    def __init__(self):
        self._lock = Lock()
        self._entries = {}
        self._recordings = {}
        self._same_master = {}

    def remember(self, cache_key, track_id, isrc, identity):
        isrc = _normalize_isrc(isrc)
        track_id = str(track_id)
        if (not isrc or not isinstance(cache_key, str) or not _SHA256.fullmatch(cache_key)
                or not _TRACK_ID.fullmatch(track_id) or not _valid_identity(identity)):
            return False
        entry = CacheEquivalent(cache_key, track_id, isrc, identity)
        with self._lock:
            previous = self._entries.get(cache_key)
            if previous == entry:
                return False
            if previous is not None and previous.isrc != isrc:
                self._recordings[previous.isrc].discard(cache_key)
                if not self._recordings[previous.isrc]:
                    del self._recordings[previous.isrc]
            self._entries[cache_key] = entry
            self._recordings.setdefault(isrc, set()).add(cache_key)
        return True

    def confirm_same_master(self, isrc, first_identity, second_identity):
        """Record a pair already validated by an offline comparison of the complete PCM."""
        isrc = _normalize_isrc(isrc)
        if (not isrc or not _valid_identity(first_identity) or not _valid_identity(second_identity)
                or first_identity == second_identity):
            return False
        pair = frozenset((first_identity, second_identity))
        with self._lock:
            confirmed = self._same_master.setdefault(isrc, set())
            if pair in confirmed:
                return False
            confirmed.add(pair)
        return True

    def has_candidate(self, isrc, available_cache_keys, *, exclude_key=None, exclude_track_id=None,
                      requested_shape=None, upgrades_only=False):
        """Use RAM evidence to decide if the selected initialization is worth fetching."""
        isrc = _normalize_isrc(isrc)
        with self._lock:
            original = self._entries.get(exclude_key) if upgrades_only else None
            confirmed = self._same_master.get(isrc, ())
            for key in self._recordings.get(isrc, ()):
                entry = self._entries[key]
                if key == exclude_key or entry.track_id == exclude_track_id or key not in available_cache_keys:
                    continue
                if requested_shape is None:
                    return True
                cached = entry.identity
                rate, depth = requested_shape
                if cached.sample_rate < rate or cached.bit_depth < depth:
                    continue
                if cached.shape == requested_shape:
                    if not upgrades_only:
                        return True
                    continue
                # A higher native format always needs direct offline proof.
                # The fresh selected fingerprint must still match in candidates().
                if original is not None:
                    if (original.isrc == isrc and original.identity.shape == requested_shape
                            and frozenset((original.identity, cached)) in confirmed):
                        return True
                elif any(cached in pair and any(proof.shape == requested_shape for proof in pair)
                         for pair in confirmed):
                    return True
        return False

    def candidates(self, isrc, requested_identity, available_cache_keys):
        """Return candidates for which the caller still needs authorization and a full cache file."""
        isrc = _normalize_isrc(isrc)
        if not isrc or not _valid_identity(requested_identity):
            return ()
        with self._lock:
            confirmed = self._same_master.get(isrc, ())
            matches = []
            for cache_key in self._recordings.get(isrc, ()):
                if cache_key not in available_cache_keys:
                    continue
                entry = self._entries[cache_key]
                cached = entry.identity
                if (cached.sample_rate >= requested_identity.sample_rate
                        and cached.bit_depth >= requested_identity.bit_depth
                        and (cached == requested_identity
                             or frozenset((cached, requested_identity)) in confirmed)):
                    matches.append(entry)
        return tuple(sorted(matches, key=lambda entry: (-entry.identity.sample_rate,
                                                        -entry.identity.bit_depth, entry.cache_key)))

    @classmethod
    def load(cls, path):
        index = cls()
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return index
        if (not isinstance(data, dict) or type(data.get("version")) is not int
                or data["version"] != _VERSION):
            return index
        entries = data.get("entries")
        same_master = data.get("same_master")
        if not isinstance(entries, list) or not isinstance(same_master, list):
            return index
        for value in entries:
            try:
                identity = FlacInitIdentity(**value["identity"])
                index.remember(value["cache_key"], value["track_id"], value["isrc"], identity)
            except (KeyError, TypeError):
                continue
        for value in same_master:
            try:
                first = FlacInitIdentity(**value["first"])
                second = FlacInitIdentity(**value["second"])
                index.confirm_same_master(value["isrc"], first, second)
            except (KeyError, TypeError):
                continue
        return index

    def save(self, path):
        path = Path(path)
        with self._lock:
            entries = tuple(self._entries.values())
            same_master = [(isrc, *sorted(pair, key=lambda identity: identity.init_sha256))
                           for isrc, pairs in self._same_master.items() for pair in pairs]
        data = {
            "version": _VERSION,
            "entries": [asdict(entry) for entry in sorted(entries, key=lambda entry: entry.cache_key)],
            "same_master": [dict(isrc=isrc, first=asdict(first), second=asdict(second))
                            for isrc, first, second in sorted(same_master, key=lambda pair: (
                                pair[0], pair[1].init_sha256, pair[2].init_sha256,
                            ))],
        }
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                    prefix=f".{path.name}.", delete=False) as output:
                temporary = Path(output.name)
                json.dump(data, output, separators=(",", ":"))
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(path)
            parent_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
