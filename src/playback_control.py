"""Single control-thread consumer for the optional Rust session.

post schedules a one-shot callback on the owning loop, never synchronously.
fetch and decode return owned leases. decode borrows the compressed lease,
load borrows PCM only until the native player has duplicated its descriptor.
The output adapter returns True from stop only after confirmed quiescence.
Otherwise the caller must deliver the matching stopped receipt later.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import logging
import sys
import threading
import time

from tidal_memory import (AudioCapacityError, Cancelled, CatalogNetworkError, CatalogTrackUnavailable,
                          ForegroundResolutionRequired, InvalidRecordingError, MediaRouteError,
                          NoLosslessSource)


def _log_worker_failure(step, error):
    # Never format a provider exception, its class name, or a frame's path.
    known = (AudioCapacityError, CatalogNetworkError, CatalogTrackUnavailable, ForegroundResolutionRequired,
             NoLosslessSource, MediaRouteError, InvalidRecordingError, ValueError, RuntimeError, OSError,
             TimeoutError, ConnectionError, BlockingIOError, MemoryError, TypeError, AttributeError)
    category = next((cls.__name__ for cls in known if type(error) is cls), "other")
    modules = ("playback_control", "session_audio", "session_renewal", "tidal_memory",
               "tidal_cache_equivalence", "tidal_cache_gate", "tidal_ram_start", "_rust.transfer")
    phases = {"_probe_selected_source": ".probe", "_source_shape": ".probe",
              "_stage_quiet_cache": ".cache", "_music_cache_window": ".cache",
              "flush_quiet_cache": ".cache", "_prepare_pcm": ".pcm",
              "_resolve_source": ".manifest", "_session_manifest": ".manifest",
              "decode_in_worker": ".worker", "before_decode": ".before_decode"}
    phase = ""
    location = "unknown:0"
    tb = BaseException.__traceback__.__get__(error)
    while tb:
        for name in modules:
            module = sys.modules.get(name)
            if module is not None and tb.tb_frame.f_globals is vars(module):
                location = f"{name.split('.')[-1]}.py:{tb.tb_lineno}"
                if name == "tidal_memory":
                    phase = phases.get(tb.tb_frame.f_code.co_name, phase)
                break
        tb = tb.tb_next
    logging.getLogger(__name__).warning(
        "TIDAL session worker step=%s exception=%s source=%s",
        step + phase if step in ("fetch", "decode") else "other", category, location)


@dataclass(eq=False)
class _Job:
    op: dict
    source: object = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    request_id: int | None = None
    started_as_prefetch: bool = False
    title: str = ""
    activity: tuple = ("", None)
    last_update: float = 0

    def note_activity(self, stage, done=0, total=0):
        if not self.current():
            return False
        percent = None
        if stage == "download" and type(total) is int and type(done) is int and 0 <= done <= total and total:
            percent = done * 100 // total
        old = self.activity
        if old == (stage, percent):
            return False
        # One producer per job. The owner always sees one complete pair,
        # including when an in-flight prefetch is promoted to foreground.
        self.activity = stage, percent
        now = time.monotonic()
        if (stage == old[0] and (percent is None) == (old[1] is None)
                and percent not in (0, 100) and now - self.last_update < 0.25):
            return False
        self.last_update = now
        return True

    def note_title(self, title):
        if type(title) is str and title and self.current():
            self.title = title
            return True
        return False

    def selected(self):
        return self.request_id is not None and self.current()

    def __call__(self):
        return self.current()

    def current(self):
        return not self.cancelled.is_set()


class PlaybackControl:
    def __init__(self, session, io, post):
        self._owner = threading.get_ident()
        self._session, self._io, self._post = session, io, post
        if any(session.snapshot()[k] for k in ("queue", "output", "pending", "prefetch")):
            raise ValueError("requires an unbound playback session")
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="tidal-session")
        self._running = set()
        self._waiting = {}
        self._encoded = {}
        self._busy = self._closing = self.closed = False

    def snapshot(self):
        return self._session.snapshot()

    def fetching_title(self, pending):
        self._check()
        for job in self._running:
            if (job.current() and job.op["kind"] == "fetch"
                    and job.op["object"] == pending["object"]
                    and job.op["track_id"] == pending["track_id"]):
                return job.title
        return ""

    def source_metadata(self):
        """Read immutable SDK source information only while its lease is held."""
        self._check()
        return [lease.audio for lease in (*self._encoded.values(),
                *(job.source for job in (*self._running, *self._waiting.values()) if job.current()))
                if lease is not None]

    def fetching_activity(self, pending):
        self._check()
        for job in self._running:
            if (job.selected() and job.request_id == pending["request_id"]
                    and job.op["object"] == pending["object"]):
                return job.activity
        return "", None

    def _check(self):
        if threading.get_ident() != self._owner or self._busy:
            raise RuntimeError("playback dispatch must run serially on the control loop")

    def shutdown(self):
        self._check()
        if not self._closing:
            self._closing = True
            self.dispatch("stop")

    def dispatch(self, event, *args):
        self._check()
        if self.closed or (self._closing and event not in ("stop", "stopped", "device_lost")):
            raise RuntimeError("playback control shutting down")
        self._busy = True
        try:
            result = self._apply(event, *args)
            result["snapshot"] = self.snapshot()
            return result
        finally:
            self._busy = False
            self._drain()

    def _restore_paused(self, *args):
        # The empty session can only propose a fetch. Hold that work locally
        # until Rust has disarmed autoplay for this exact request, before even
        # registering the job that dispatch's finally block would drain.
        before = self.snapshot()
        conflict = {"outcome": "conflict", "http_status": 409, "work": []}
        if any(before[key] is not None for key in ("queue", "output", "pending", "prefetch")):
            return dict(conflict, snapshot=before)
        result = self._session.apply("restore", *args)
        if result["outcome"] != "applied":
            return result
        try:
            pending = result["snapshot"]["pending"]
            paused = self._session.apply("transport", 1, pending["request_id"], 0, 3)
            actual = paused["snapshot"]["pending"]
            if ([op["kind"] for op in result["work"]] == ["fetch"]
                    and paused["outcome"] == "applied" and not paused["work"] and actual
                    and actual["request_id"] == pending["request_id"] and actual["autoplay"] is False):
                result["snapshot"] = paused["snapshot"]
                return result
        except Exception:
            self._apply("stop")
            raise
        self._apply("stop")
        return dict(conflict, snapshot=self.snapshot())

    def _apply(self, event, *args, pcm=None):
        result = (self._restore_paused(*args) if event == "restore_paused"
                  else self._session.apply(event, *args))
        skip = result["snapshot"].get("last_skip")
        if (skip and result["outcome"] == "applied" and args and skip["request_id"] == args[0]
                and event in ("capacity_failed", "no_lossless", "route_failed",
                              "track_unavailable", "invalid_recording")):
            logging.getLogger(__name__).info(
                "TIDAL session skip request_id=%d track_id=%d occurrence=%d reason=%s next_index=%d",
                skip["request_id"], skip["track_id"], skip["occurrence"], skip["reason"],
                result["snapshot"]["pending"]["cursor"])
        for op in result.pop("work"):
            kind = op["kind"]
            key = op.get("object")
            if kind in ("cancel", "cancel_prefetch"):
                self._cancel(key)
            elif kind in ("fetch", "decode"):
                source = self._encoded.pop(key) if kind == "decode" else None
                # Rust emits Decode only for a selected complete source after
                # the previous output has acknowledged stop. Bind on the owner.
                if kind == "decode" and (prepare := getattr(self._io, "prepare_decode", None)):
                    try:
                        prepare(source)
                    except Exception as error:
                        source.close()
                        if not isinstance(error, Cancelled):
                            _log_worker_failure("decode", error)
                        self._apply("decode_failed", op["request_id"])
                        continue
                # Only at a natural boundary can a completed spare coexist
                # with a new selection. Resolve the primary before allocating
                # any input. Rust will release or promote the spare first.
                if kind == "fetch" and result["snapshot"]["pending"] and result["snapshot"]["prefetch"]:
                    op["defer_input"] = True
                self._waiting[key] = _Job(op, source)
            else:
                self._output(op, pcm)
        # Rust can promote an already running prefetch without emitting Fetch.
        pending = result["snapshot"]["pending"]
        if pending:
            for job in (*self._running, *self._waiting.values()):
                if job.op["object"] == pending["object"]:
                    job.request_id = pending["request_id"]
        return result

    def _output(self, op, pcm):
        kind = op["kind"]
        binding = op["request_id"], op["generation"]
        if kind == "stop_output":
            # Uncertain shutdown must never authorize another load.
            if self._io.stop(binding):
                self._apply("stopped", *binding)
            return
        try:
            if kind == "control" and self._session.can_control(*binding):
                frame = self._io.control(op)
                reply = ("controlled", *binding, frame)
            elif kind in ("load", "load_paused") and self._session.can_load(*binding):
                start = op.get("start_frame", 0)
                rate = (self._io.load(pcm, binding, kind == "load", start_frame=start)
                        if start else self._io.load(pcm, binding, kind == "load"))
                reply = ("loaded_at_rate", *binding, rate)
            else:
                raise RuntimeError("invalid output operation")
            if type(reply[-1]) is not int or not 0 <= reply[-1] < 2**64:
                raise ValueError("invalid output receipt")
        except Exception:
            reply = ("output_failed", *binding)
        self._apply(*reply)

    def _cancel(self, key):
        job = self._waiting.pop(key, None)
        if job and job.source is not None:
            job.source.close()
        for running in self._running:
            if running.op["object"] == key:
                running.cancelled.set()
        source = self._encoded.pop(key, None)
        if source is not None:
            source.close()

    def _drain(self):
        if self._closing:
            if not self._running and not self.snapshot()["output"]:
                self._pool.shutdown(wait=False)
                self._session.close()
                self.closed = True
            return
        # Keep cancelled futures out of the executor queue during rapid skips.
        for key, job in list(self._waiting.items()):
            # Cancellation is cooperative. Wait for old leases to be returned
            # before making a capacity decision or starting a decode.
            if self._running:
                continue
            del self._waiting[key]
            job.started_as_prefetch = not job.selected()
            self._running.add(job)
            future = self._pool.submit(self._worker, job)
            future.add_done_callback(lambda f, j=job: self._post(lambda: self._finish(j, f)))

    def prepare_disk_offer(self, key, lease):
        # An in-flight refresh belongs to the same Rust object. EOS may move
        # its lease to _waiting. The normal drain then hands it to decode.
        self._check()
        if (self._closing or self._busy or self._running or self._waiting
                or self._encoded.get(key) is not lease):
            return
        job = _Job({"object": key, "kind": "disk_offer"}, source=lease)
        self._running.add(job)
        future = self._pool.submit(self._io.cache.prepare_disk_offer, self._io.backend,
                                   lease.audio, self._io._guard(job))
        future.add_done_callback(lambda f: self._post(lambda: self._finish(job, f)))

    def _worker(self, job):
        if job.source is None:
            try:
                return self._io.fetch(job.op, job)
            except (CatalogNetworkError, MediaRouteError) as error:
                # Signed media already has a Rust retry budget. Only the
                # single-use FLAC path must get a fresh offer to try again.
                if isinstance(error, MediaRouteError) and not error.single_use_flac:
                    raise
                phase = "catalog" if isinstance(error, CatalogNetworkError) else "media"
            # Wait off the control loop, after releasing the old exception,
            # cache claim, source locks and transport. Promotion keeps this job.
            if job.cancelled.wait(1.0) or not getattr(self._io, "authorized", lambda: True)():
                raise Cancelled()
            logging.getLogger(__name__).info(
                "TIDAL session fetch retry phase=%s object=%d selected=%s",
                phase, job.op["object"], job.selected())
            return self._io.fetch(job.op, job)
        try:
            return self._io.decode(job.source, job)
        finally:
            job.source.close()

    def _finish(self, job, future):
        self._check()
        self._running.remove(job)
        self._busy = True
        lease = None
        try:
            if job.op["kind"] == "disk_offer":
                if job.current() and not self._closing:
                    try:
                        job.source.handoff = future.result()
                    except Exception:
                        # A speculative failure is not a playback verdict.
                        logging.getLogger(__name__).info("TIDAL cache lookup phase=ahead_unavailable")
                return False
            try:
                lease = future.result()
            except (NoLosslessSource, ForegroundResolutionRequired) as error:
                if (job.op["kind"] == "fetch" and job.selected()
                        and getattr(self._io, "authorized", lambda: True)()):
                    if isinstance(error, NoLosslessSource):
                        self._apply("no_lossless", job.request_id)
                    elif job.started_as_prefetch and error.verify_track is not None:
                        # Promotion may race with a deferred prefetch result.
                        # Only a selected worker can verify the lossless tiers.
                        self._waiting[job.op["object"]] = _Job(job.op, request_id=job.request_id)
                    else:
                        self._apply("source_failed", job.request_id)
                    return False
                if (isinstance(error, ForegroundResolutionRequired) and error.verify_track is not None
                        and job.op["kind"] == "fetch" and job.started_as_prefetch
                        and job.current() and not job.selected()
                        and getattr(self._io, "authorized", lambda: True)()):
                    result = self._apply("prefetch_deferred", job.op["object"])
                    if result["outcome"] == "applied":
                        logging.getLogger(__name__).info("TIDAL session prefetch deferred")
                    return False
                _log_worker_failure(job.op["kind"], error)
            except (CatalogTrackUnavailable, InvalidRecordingError) as error:
                _log_worker_failure(job.op["kind"], error)
                # A failed route proves nothing about this recording. Let it
                # reach the ordinary object failure below, never natural skip.
                event = "track_unavailable" if isinstance(error, CatalogTrackUnavailable) else "invalid_recording"
                if job.selected() and getattr(self._io, "authorized", lambda: True)():
                    self._apply(event, job.request_id)
                    return False
            except AudioCapacityError as error:
                _log_worker_failure(job.op["kind"], error)
                if job.selected() and getattr(self._io, "authorized", lambda: True)():
                    if job.op["kind"] == "fetch" and job.started_as_prefetch:
                        # The lower limit may have failed just before promotion.
                        # Re-evaluate once with a selected-only worker.
                        self._waiting[job.op["object"]] = _Job(job.op, request_id=job.request_id)
                    else:
                        self._apply("capacity_failed", job.request_id)
                    return False
            except Cancelled:
                # Media grants can expire while the job itself remains current.
                pass
            except Exception as error:
                # Worker failures are represented by typed events, never by
                # provider URLs or exception text in the public state.
                _log_worker_failure(job.op["kind"], error)
            if job.current():
                valid = getattr(lease, "valid", None)
                available = lease is not None and (valid is None or valid())
                if lease is not None and not available:
                    logging.getLogger(__name__).warning(
                        "TIDAL session worker step=%s.invalid_lease",
                        "fetch" if job.op["kind"] == "fetch" else "decode")
                key = job.op["object"]
                if job.op["kind"] == "fetch":
                    if not available:
                        receipt = self._apply("download_failed", key)
                        if (job.started_as_prefetch and job.request_id is None
                                and receipt["outcome"] == "applied"):
                            logging.getLogger(__name__).info("TIDAL session prefetch failed")
                    else:
                        self._encoded[key], lease = lease, None
                        self._apply("downloaded", key)
                elif not available:
                    self._apply("decode_failed", job.op["request_id"])
                else:
                    self._apply("pcm_ready", job.op["request_id"], lease.rate, lease.frames, pcm=lease)
        finally:
            if lease is not None:
                lease.close()
            self._busy = False
            self._drain()
        return False
