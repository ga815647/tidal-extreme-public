"""Optional playback policy for a serialized, non-realtime control host.

Only enter at rest with no outstanding work. A session starts unbound, with
queue, pending, prefetch, output and error all None. There is no legacy import.
Begin with explicit play or restore of a verified canonical order (up to 65536
tracks). Keep legacy ownership when a shuffled queue cannot be reconstructed.

Serialize dispatch in host order after apply() returns. Workers own subscriptions
and acknowledge cancel(request_id, object) or cancel_prefetch(object) locally
after releasing their resources. Recheck can_load or can_control just before
output work. A revoked load or control still requires stopped(request_id,
generation) once the output and its predecessor are both quiescent. On
control, acknowledge only the new generation.
No fd enters this API. The existing prepared PCM path duplicates the worker's
borrowed fd, Rust owns that duplicate, and the worker closes its own descriptor.
IDs are local to one session. Fence callbacks by host/session before applying.
Only submit coarse control events. Never send individual audio completions.

apply returns version, outcome, http_status, work and snapshot. Execute work
in returned order. Each work item has a kind field. Bindings use
request_id and generation. Queue keys use version and cursor. Queue rows use
track_id and original occurrence. Disabled rows have playable=False.
visible_order indexes the original rows.
Pending includes its proposed queue key, row, request_id, object, stage,
position_us and autoplay. Load or load_paused must seek to start_frame before
starting output or acknowledging loaded_at_rate. Only output.phase == "playing"
confirms advancing frames. error.rejected_load is a proposed queue key or None.
Only a verified rejected-load target permits next/previous using error.request_id
and generation 0. It grants no output ownership.

Malformed commands raise ValueError. Unbound or stale target commands return
conflict (409). Late worker events return ignored (200) with no work. Missing
or incompatible native support and use after close raise RuntimeError.
"""
import ctypes as C
import json
import threading
import weakref


ABI_VERSION = 1
POLICY_VERSION = 8
_MAX_TRACKS = 65536
# Stable ABI v1 tags. Each payload is a flat array of unsigned 64-bit integers.
_TAG = {
    "play": 1, "replace": 2, "append": 3, "reorder": 4, "remove": 5,
    "jump": 6, "legacy_jump": 7, "next": 8, "previous": 9, "transport": 10,
    "controlled": 11, "set_repeat": 12, "shuffle": 13, "prefetch": 14, "stop": 15,
    "relogin": 16, "downloaded": 17, "download_failed": 18, "decoded": 19,
    "pcm_ready": 20, "decode_failed": 21, "loaded": 22, "loaded_at_rate": 23,
    "frames": 24, "output_failed": 25, "device_lost": 26, "stopped": 27,
    "ended": 28, "watchdog_end": 29, "capacity_failed": 30, "restore": 31,
    "no_lossless": 32, "source_failed": 33, "prefetch_deferred": 34,
    "route_failed": 35, "track_unavailable": 36, "invalid_recording": 37,
    "append_flags": 38, "insert_next": 39,
}


def _bind(lib, name, result, *args):
    try:
        fn = getattr(lib, name)
    except AttributeError as exc:
        raise RuntimeError(f"playback-session unavailable (missing {name})") from exc
    fn.argtypes = list(args)
    fn.restype = result
    return fn


def _validate(args, tag=None):
    limit = 5 + 3 * _MAX_TRACKS if tag == _TAG["restore"] else _MAX_TRACKS + 3
    if tag in (_TAG["append_flags"], _TAG["insert_next"]):
        limit = 3 + 2 * _MAX_TRACKS
    if len(args) > limit or any(type(v) is not int or not 0 <= v < 2**64 for v in args):
        raise ValueError("expected bounded uint64 playback arguments")


class PlaybackSession:
    """One owned handle. Close after draining external work. No automatic fallback."""

    def __init__(self, lib, *, immediate=False):
        if (_bind(lib, "rac_session_abi_version", C.c_uint32)() != ABI_VERSION or
                _bind(lib, "rac_session_policy_version", C.c_uint32)() != POLICY_VERSION):
            raise RuntimeError("incompatible playback-session version")
        self._lock = threading.Lock()
        ptr = C.c_void_p
        self._apply = _bind(lib, "rac_session_apply", ptr, ptr, C.c_uint32,
                            C.POINTER(C.c_uint64), C.c_size_t)
        self._can_load = _bind(lib, "rac_session_can_load", C.c_int, ptr, C.c_uint64, C.c_uint64)
        self._can_control = _bind(lib, "rac_session_can_control", C.c_int, ptr, C.c_uint64, C.c_uint64)
        self._free_string = _bind(lib, "rac_free_string", None, ptr)
        free = _bind(lib, "rac_session_free", None, ptr)
        constructor = "rac_session_new_interactive" if immediate else "rac_session_new"
        self._handle = _bind(lib, constructor, ptr)()
        if not self._handle:
            raise RuntimeError("cannot allocate playback session")
        self._release = weakref.finalize(self, free, self._handle)
        # Never free a still-live handle under a daemon thread at interpreter exit.
        self._release.atexit = False

    def __copy__(self):
        raise TypeError("playback sessions have a single owner")

    def close(self):
        with self._lock:
            self._release()

    def _live(self):
        if not self._release.alive:
            raise RuntimeError("playback session closed")
        return self._handle

    def _request(self, tag, args):
        _validate(args, tag)
        values = (C.c_uint64 * len(args))(*args)
        with self._lock:
            raw = self._apply(self._live(), tag, values, len(args))
        # The returned allocation lives independently of the session.
        if not raw:
            raise ValueError("invalid playback event payload")
        try:
            result = json.loads(C.string_at(raw))
            if result is None:
                raise RuntimeError("playback session failed")
            return result
        finally:
            self._free_string(raw)

    def snapshot(self):
        return self._request(0, ())

    def apply(self, event, *args):
        """Queue keys are (version, cursor), bindings (request_id, generation).

        Play accepts cursor then track IDs. Replace prepends the queue key.
        Append takes the key then IDs. Append_flags and insert_next take
        the key, count, IDs and exactly count playable flags (0/1) in
        batch order. Insert_next requires no pending selection.
        Restore takes visible cursor, repeat, shuffle (0/1), position in us,
        count, canonical IDs, then the full permutation of original indices.
        Optionally append count playable flags (0/1) in canonical order.
        Every occurrence of the same ID must have the same availability.
        A known disabled ID cannot be re-enabled by omitting the flags.
        The serialized host must validate the expected version before restore.
        Shuffle takes a key then original indices, empty to restore. Repeat is
        off/one/all = 0/1/2. Transport takes target (output/pending/rejected =
        0/1/2), request, generation (0 for non-output), command (next, previous,
        stop, pause, resume, seek = 0..5), plus absolute frame only for seek.
        """
        if type(event) is not str or event not in _TAG:
            raise ValueError("unknown playback event")
        return self._request(_TAG[event], args)

    def can_load(self, request_id, generation):
        _validate((request_id, generation))
        with self._lock:
            return bool(self._can_load(self._live(), request_id, generation))

    def can_control(self, request_id, generation):
        _validate((request_id, generation))
        with self._lock:
            return bool(self._can_control(self._live(), request_id, generation))
