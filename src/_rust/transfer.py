"""Opt-in, serialized media worker for the isolated playback host."""
from contextlib import nullcontext
import ctypes as c
import json
import os
import threading
import time

from tidal_memory import (Cancelled, DashStream, InvalidRecordingError, MediaRouteError, Recording, _media_expiry,
                          _missing_dash_expiry, check_current, provider_url)
from tidal_cache_equivalence import FMP4_INIT_LIMIT


_Poll = c.CFUNCTYPE(c.c_int, c.c_uint64, c.c_uint64, c.c_uint64)
_ProgressPoll = c.CFUNCTYPE(c.c_int, c.c_uint64, c.c_uint64, c.c_uint64, c.c_uint64)


class _Receipt(c.Structure):
    _fields_ = [(k, c.c_uint64) for k in
                ("attempts", "received_bytes", "encoded_bytes", "peak_bytes")]


def _manifest(dash, codec="FLAC"):
    if (not dash.representation.strip() or not dash.timescale or dash.timescale < 0
            or len(dash.timeline) != len(dash.starts) or not 1 <= dash.count <= 20000):
        raise ValueError("missing DASH representation or timeline")
    timeline = []
    tick = None
    for start, (duration, repeat) in zip(dash.starts, dash.timeline):
        if start is not None:
            if start < 0 or tick is not None and tick != start:
                raise ValueError("discontinuous DASH timeline")
            tick = start
        if tick is None or duration <= 0 or repeat < 0 or len(timeline) + repeat >= dash.count:
            raise ValueError("invalid DASH timeline")
        for _ in range(repeat + 1):
            timeline.append((tick, duration))
            tick += duration
    if len(timeline) != dash.count:
        raise ValueError("incomplete DASH timeline")
    return dict(kind="dash", initialization=dash.initialization, media=dash.media_template,
                representation=dash.representation, codec=codec, timescale=dash.timescale,
                timeline=timeline, start=dash.start)


class RustTransfer:
    """One account, one fixed route per native owner. Never replace a busy owner."""

    def __init__(self, lib, *, route="direct", proxy=None, width=3):
        self._validate_width(width)
        if not ((route == "direct" and proxy is None) or (route == "warp" and proxy)):
            raise ValueError("requires direct or fixed loopback WARP")
        address = (proxy or "").encode("ascii")
        if getattr(lib, "rac_transfer_abi_version", lambda: 0)() != 2:
            raise RuntimeError("unsupported Rust transfer ABI")
        lib.rac_transfer_new.argtypes = [c.c_char_p, c.c_size_t]
        lib.rac_transfer_new.restype = c.c_void_p
        lib.rac_transfer_free.argtypes = [c.c_void_p]
        lib.rac_transfer_free.restype = None
        extended = getattr(lib, "rac_transfer_fetch_progress", None)
        self._poll = _ProgressPoll if extended else _Poll
        self._fetch = extended or lib.rac_transfer_fetch
        self._fetch.argtypes = [c.c_void_p, c.c_char_p, c.c_size_t, self._poll,
                                c.c_char_p, c.c_size_t, c.POINTER(_Receipt)]
        self._fetch.restype = c.c_int
        self._lock = threading.Lock()
        self._occupied = 0
        self._lib = lib
        self._route = route
        self._width = 3
        self.last_width = None
        self.last_receipt = None
        self._handle = lib.rac_transfer_new(address, len(address))
        if not self._handle:
            raise ValueError("invalid transfer route")
        try:
            self.set_width(width)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _validate_width(width):
        if type(width) is not int or width not in (3, 4, 6):
            raise ValueError("invalid DASH width")

    @property
    def width(self):
        """Configured ceiling. Unknown lengths can reduce actual concurrency."""
        return self._width

    @property
    def route(self):
        return self._route

    @property
    def busy(self):
        return self._lock.locked()

    def select_warp(self, enabled):
        """Swap only between synchronous jobs. Cached guards keep the same worker."""
        if type(enabled) is not bool:
            raise ValueError("invalid media route")
        if not self._lock.acquire(blocking=False):
            raise BlockingIOError("transfer busy")
        try:
            if not self._handle:
                raise RuntimeError("transfer closed")
            route = "warp" if enabled else "direct"
            if self._route == route:
                return
            proxy = "socks5h://127.0.0.1:40181" if enabled else None
            # Build and configure before publishing. On failure the old owner
            # and its connection pool stay intact. Close the old pool on success.
            with RustTransfer(self._lib, route=route, proxy=proxy, width=self._width) as new:
                self._handle, new._handle = new._handle, self._handle
                self._route = route
                self.last_width = self.last_receipt = None
        finally:
            self._lock.release()

    def set_width(self, width):
        """Change the idle owner's DASH ceiling without resetting provider holds."""
        self._validate_width(width)
        if not self._lock.acquire(blocking=False):
            raise BlockingIOError("transfer busy")
        try:
            if not self._handle:
                raise RuntimeError("transfer closed")
            if self._width == width:
                return
            setter = getattr(self._lib, "rac_transfer_set_width", None)
            if setter is None:
                raise RuntimeError("Rust transfer width extension unavailable")
            setter.argtypes = [c.c_void_p, c.c_uint32]
            setter.restype = c.c_int
            if setter(self._handle, width) != 0:
                raise RuntimeError("Rust transfer width rejected")
            self._width = width
        finally:
            self._lock.release()

    def growing_bytes(self):
        """Already written payload inside the current synchronous budget check."""
        return self._occupied

    def ready(self, lib):
        return self._lib is lib and bool(self._handle)

    def close(self):
        with self._lock:
            if self._handle:
                self._lib.rac_transfer_free(self._handle)
                self._handle = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def initialization(self, source, *, current, limit):
        # Called under DashInitialization.lock. Do not repeat an equivalence
        # request on the Python transport or fetch this init twice on a fresh grant.
        with self._lock:
            recording = self._run(source, current, limit, None, source.selection, True)
            try:
                return os.pread(recording.fd, FMP4_INIT_LIMIT, 0)
            finally:
                recording.close()

    def fetch(self, source, *, current, limit, progress, selection):
        # As in _dash_init, always acquire the per-source lock before the owner.
        lock = source.uri.initial.lock if isinstance(source.uri, DashStream) else nullcontext()
        with lock, self._lock:
            self.last_receipt = None
            self.last_width = None
            return self._run(source, current, limit, progress, selection, False)

    def _run(self, source, current, limit, progress, selection, probe):
        check_current(current)
        grant, uri = source.grant, source.uri
        dash = isinstance(uri, DashStream)
        selected = getattr(current, "selected", lambda: False)
        aac = (source.codec == "AAC" and not probe and not source.full_dash_flac
               and source.aac_once is not None and not source.allow_persistent_cache and selected())
        if (not self._handle or grant is None or grant.revoked.is_set() or not grant.scope.shareable()
                or selection != source.selection or source.account_id != grant.scope.account
                or str(getattr(source.track, "id", "")) != selection[0] or selection[1] != grant.scope.quality
                or getattr(source.track, "allow_streaming", None) is False
                or (not aac and source.codec != "FLAC") or not source.require_codec
                or (dash and not source.full_dash_flac and not aac)
                or (not dash and (not uri or not provider_url(uri) or probe))):
            raise Cancelled("unauthorized media")
        single = grant.expires is None
        if (_media_expiry(uri) != grant.expires or single and not
                (dash and _missing_dash_expiry(uri) or aac and not dash)):
            raise Cancelled("unverified expiry")
        if aac and not source.aac_once.acquire(blocking=False):
            raise Cancelled("AAC selection retired")
        if time.monotonic() >= grant.deadline:
            raise Cancelled("expired media")
        initial = b""
        if dash:
            request = _manifest(uri, source.codec)
            state = uri.initial
            if state.revoked:
                raise Cancelled("media authorization revoked")
            if probe:
                if single and (state.init_requested or state.media_requested):
                    raise Cancelled("initialization already consumed")
                state.init_requested = True
                request = dict(kind="file", url=uri.initialization)
            else:
                if single and (state.media_requested or state.init_requested and not state.data):
                    raise Cancelled("media already consumed")
                state.media_requested = True
                initial, state.data = state.data or b"", None
        else:
            request = dict(kind="file", url=uri)
        maximum = FMP4_INIT_LIMIT if probe else 3 * 1024**3

        def admit(charge, occupied):
            if not 0 <= occupied <= charge:
                raise ValueError("invalid transfer occupancy")
            self._occupied = occupied + len(initial)
            try:
                limit(charge + len(initial))
            finally:
                self._occupied = 0

        # A non-empty part plus sink must fit even before the first GET.
        admit(2, 0)
        # The local offer window fences each dispatch, including retries. Only
        # the provider's actual expiry limits an already admitted receive.
        ttl_ms = min(int((grant.deadline - time.monotonic()) * 1000), 600_000)
        source_ttl_ms = None if single else int((grant.expires - time.time()) * 1000)
        if source_ttl_ms is not None:
            ttl_ms = min(ttl_ms, source_ttl_ms)
        if ttl_ms < 1:
            raise Cancelled("expired media")
        request.update(single=single or probe or aac, limit=maximum, ttl_ms=ttl_ms,
                       source_ttl_ms=source_ttl_ms, check_dispatch=True)
        data = json.dumps(request, separators=(",", ":")).encode("ascii")
        if len(data) > 1024**2 or len(initial) > FMP4_INIT_LIMIT:
            raise ValueError("oversize media descriptor")

        count = uri.count if dash and not probe else 0
        previous = None
        errors = []

        def valid(*, denied=False):
            check_current(current)
            if (not single and time.time() >= grant.expires
                    or not denied and (grant.revoked.is_set() or dash and state.revoked)
                    or getattr(source.track, "allow_streaming", None) is False):
                raise Cancelled("expired or revoked media")

        @self._poll
        def poll(charge, done, occupied, total=0):
            nonlocal previous
            if errors:
                return -1
            try:
                valid()
                if charge:
                    # Real reservations include both buffers and start at two
                    # bytes. One marks a fresh dispatch on this descriptor.
                    if charge == 1 and not occupied:
                        if time.monotonic() >= grant.deadline:
                            raise Cancelled("expired media offer")
                    else:
                        admit(charge, occupied)
                point = done, count if dash else total
                if progress and previous != point:
                    progress("download", *point)
                    previous = point
                return int(bool(selected()))
            except BaseException as error:
                # Never unwind across ctypes. Wait for Rust's exit acknowledgement.
                errors.append(error)
                return -1

        receipt = _Receipt()
        fd = self._fetch(self._handle, data, len(data), poll, initial, len(initial), c.byref(receipt))
        try:
            # A denial belongs to the grant even if its subscriber has left.
            if fd == -4:
                grant.revoked.set()
                if dash:
                    state.revoked = True
            if errors:
                raise errors[0]
            valid(denied=fd == -4)
            if fd == -4:
                raise ValueError("media authorization rejected")
            if fd == -2:
                raise Cancelled("media transfer retired")
            if fd == -3:
                if probe:
                    raise ConnectionError("media probe failed")
                # This grant allowed one receive only. A retry must resolve a
                # new offer through the session, never reuse this URL or prefix.
                raise MediaRouteError("media route failed", single_use_flac=single and dash and not aac)
            if fd == -5:
                raise OSError("RAM sink failed")
            if fd < 0:
                raise ValueError("incomplete or invalid media")
            size = os.fstat(fd).st_size
            if (not 0 < size <= maximum or size != receipt.encoded_bytes
                    or receipt.attempts not in range(1, 2 if request["single"] else 4)
                    or receipt.peak_bytes < size * 2):
                raise ValueError("invalid transfer receipt")
            # A complete HTTP body can still be an error page or the wrong
            # representation. Inspect RAM before the session may retire A.
            if aac:
                # Verify the container here and the actual audio codec in the
                # stopped PCM window. No AAC is eligible for the FLAC cache.
                if os.pread(fd, 4, 4) != b"ftyp":
                    raise InvalidRecordingError("invalid TIDAL AAC container")
            elif (source.bit_depth not in (16, 24) or source.sample_rate <= 0
                    or (dash and os.pread(fd, 4, 4) != b"ftyp")
                    or not source.matches_flac(fd)):
                raise InvalidRecordingError("invalid or mismatched TIDAL FLAC header")
            valid()
            if not probe:
                self.last_width = self._width if dash else None
                self.last_receipt = dict(route=self._route, fragments=count, attempts=receipt.attempts,
                                         received_bytes=receipt.received_bytes, encoded_bytes=size,
                                         peak_bytes=receipt.peak_bytes + len(initial))
            return Recording(fd)
        except BaseException:
            if fd >= 0:
                os.close(fd)
            raise
