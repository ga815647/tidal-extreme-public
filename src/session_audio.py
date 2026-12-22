"""RAM daily adapter for an isolated, opt-in playback control loop."""
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import threading

from tidal_memory import ResolutionScope, check_current
from session_queue import QueueDisplay, Selection

logger = logging.getLogger(__name__)


@dataclass
class _Lease:
    cache: object
    backend: object
    audio: object
    encoded: object = None
    prepared: bool = False
    handoff: object = None
    renewal: object = None

    def valid(self):
        if self.audio.authorized_for_replay(self.backend, self.renewal):
            return True
        with self.cache.state_lock:
            return self.cache.session_resident_locked(self.backend, self.audio, self.encoded, self.renewal)

    @property
    def rate(self):
        return self.audio.pcm.rate

    @property
    def frames(self):
        return self.audio.pcm.frames

    def close(self):
        self.cache.release_session_input(self.encoded)
        if self.prepared:
            with self.cache.state_lock:
                unused = self.cache.ready.pop(self.audio.uri, None)
            if unused:
                unused.close()


class SessionAudio:
    """Exclusive adapter. Capture ticket at notification, never at delivery."""

    def __init__(self, cache, backend, player, *, transfer=None):
        if (not cache.ram_daily or player.prepared_output_mode != "source-pages"
                or player.prepared_generation is not None or player.is_playing()
                or cache.preparation or cache.next_downloads or cache.ready or cache.session_inputs):
            raise RuntimeError("requires idle RAM playback")
        self.cache, self.backend, self.player = cache, backend, player
        if transfer is not None:
            from _rust.transfer import RustTransfer
            if not isinstance(transfer, RustTransfer) or not transfer.ready(player._rust.lib):
                raise ValueError("requires transfer from the same loaded Rust core")
        self.transfer = transfer
        self._scope = ResolutionScope.capture(backend)
        self.renewal = None
        self.library_store = None
        self.library = None
        self.ticket = None
        self._serial = 0
        self._reported_out = None
        self.report_session = False
        self.title_changed = None
        self.claim_output = None
        self._paused_frame = None

    def authorized(self):
        if self.renewal is not None:
            return self.renewal.authorized()
        # This isolated trial cannot independently authenticate token renewal.
        # Even same-account credential replacement requires a fresh trial.
        # Stop, pause and shutdown remain available in the old epoch.
        return self._scope == ResolutionScope.capture(self.backend)

    def _guard(self, current):
        def guard():
            return current() and self.authorized()
        guard.transfer = self.transfer
        guard.renewal = self.renewal
        guard.selected = getattr(current, "selected", lambda: False)
        def note_title(title):
            if current.note_title(title) and current.selected() and self.title_changed:
                self.title_changed(current.op["object"])
        guard.note_title = note_title if hasattr(current, "note_title") else None
        def note_activity(*args):
            if current.note_activity(*args) and args[0] != "resolve" and current.selected() and self.title_changed:
                self.title_changed(current.op["object"])
        guard.note_activity = note_activity if hasattr(current, "note_activity") else None
        return guard

    def fetch(self, row, current):
        if self.renewal is not None:
            self.renewal.before_fetch(current)
        if not self.authorized():
            raise RuntimeError("trial authorization changed")
        guard = self._guard(current)
        if row.get("defer_input"):
            guard.defer_input = True
        audio, encoded = self.cache.session_source(self.backend, row["track_id"], guard)
        return _Lease(self.cache, self.backend, audio, encoded, renewal=self.renewal)

    def prepare_decode(self, source):
        # An index hit is only a promise. The file can vanish before the
        # stopped window and require another fetch. PCM hits bind at load.
        if self.renewal and self.authorized() and not source.valid():
            # This input has no verified resident proof. The selected worker
            # must acquire a fresh source before it can claim the output.
            return
        if self.claim_output and source.encoded is not None:
            self._prepare_output(source)

    def _prepare_output(self, source):
        p = self.player

        def eligible():
            return (not self.ticket and p.prepared_generation is None and not p.is_playing()
                    and p.prepared_output_mode == "source-pages" and source.valid() and self.authorized())

        if not eligible():
            raise RuntimeError("not ready to claim session output")
        # A fresh engine has no driver until configure_audio binds it. The
        # format query checks that live driver as well as DSP and unity gain.
        if getattr(p, "exclusive_lock_mode", None) is False or not p.can_load_prepared_pcm_format("S32LE"):
            self.claim_output()
            if not eligible() or not p.can_load_prepared_pcm_format("S32LE"):
                raise RuntimeError("session output not ready for native PCM")

    def decode(self, source, current):
        guard = self._guard(current)
        refresh = self.renewal and not source.valid()
        if refresh:
            check_current(guard)
            source.close()
            source.encoded = None
            source.audio, source.encoded = self.cache.session_source(
                self.backend, source.audio.selection[0], guard)
        if self.claim_output and (refresh or source.encoded is None) and not source.audio.pcm:
            def input_ready(valid):
                # Only the worker waits. A queued STOP or replacement retires
                # the job before the owner can claim the device.
                done = Future()

                def bind():
                    try:
                        check_current(valid)
                        self._prepare_output(source)
                    except Exception as error:
                        done.set_exception(error)
                    else:
                        done.set_result(None)
                    return False

                try:
                    self._schedule(bind)
                    done.result()
                except ValueError as error:
                    # The cache treats ValueError as corrupt media. A failed
                    # output setting must never discard a valid recording.
                    raise RuntimeError("session output configuration failed") from error

            if source.encoded is not None:
                input_ready(guard)
            else:
                guard.input_ready = input_ready
        ticket, source.handoff = source.handoff, None
        audio = self.cache.session_decode(self.backend, source.audio, source.encoded, guard, handoff=ticket)
        return _Lease(self.cache, self.backend, audio, prepared=True, renewal=self.renewal)

    def _bind(self, binding):
        self._serial += 1
        self.ticket = (binding, self.player.prepared_generation, self._serial)

    def _check_output(self):
        p = self.player
        if (p.prepared_generation is None or self.ticket[1] != p.prepared_generation
                or p.output_error or p.prepared_output_failure):
            raise RuntimeError("prepared output failed")

    def _play(self):
        if self.library and not self.library.can_start():
            raise RuntimeError("library choice required")
        self.player.play()
        self._check_output()
        status = self.player.get_prepared_output_status() or {}
        if status.get("generation") != self.ticket[1] or status.get("actual") != "source-pages":
            raise RuntimeError("unconfirmed Source Pages route")

    def load(self, lease, binding, autoplay, *, start_frame=0):
        if self.library and not self.library.can_start():
            raise RuntimeError("library choice required")
        p, audio = self.player, lease.audio
        if (self.ticket or p.prepared_generation is not None or not lease.valid()
                or not self.authorized() or p.prepared_output_mode != "source-pages"):
            raise RuntimeError("output or authorization changed")
        if type(start_frame) is not int or not 0 <= start_frame < lease.frames:
            raise RuntimeError("invalid prepared start frame")
        if self.claim_output:
            self.claim_output()
            if (not self.authorized() or not lease.valid() or p.prepared_generation is not None
                    or p.prepared_output_mode != "source-pages"
                    or not p.can_load_prepared_pcm_format(audio.pcm.sample_format)):
                raise RuntimeError("authorization or output changed while claiming device")
        p.hint_source_format(audio.pcm.source_bit_depth or audio.bit_depth, audio.pcm.source_rate)
        if self.library_store:
            # Finish an idle edit before claiming a generation. The guard
            # stays armed through pause, seek and uncertain stop receipts.
            self.library_store.output_starting()
        try:
            if self.cache.load(p, audio.uri, audio, backend=self.backend, renewal=self.renewal) is False:
                raise RuntimeError("prepared source no longer available")
        finally:
            self._bind(binding)
        self._check_output()
        if start_frame:
            frame = p.seek_prepared_frame(self.ticket[1], start_frame, lease.rate)
            self._check_output()
            if type(frame) is not int or frame != start_frame:
                raise RuntimeError("prepared seek not confirmed")
        if not self.authorized() or not lease.valid() or p.prepared_output_rate != lease.rate:
            raise RuntimeError("source changed at load")
        self._paused_frame = None if autoplay else start_frame
        if autoplay:
            self._play()
        self.cache.active_transport_id = binding[0]
        return p.prepared_output_rate

    def control(self, op):
        p = self.player
        old = op["request_id"], op["previous_generation"]
        if not self.ticket or self.ticket[0] != old or self.ticket[1] != p.prepared_generation:
            raise RuntimeError("stale output")
        self._bind((op["request_id"], op["generation"]))
        self._check_output()
        if op["command"] == "seek":
            frame = p.seek_prepared_frame(self.ticket[1], op["frame"], p.prepared_output_rate)
            if self._paused_frame is not None:
                self._paused_frame = frame
            return frame
        if op["command"] == "resume":
            # A paused seek deliberately clears the previous run's OUT proof.
            # Resume at the acknowledged seek cursor, not its stale predecessor.
            if self._paused_frame is None:
                raise RuntimeError("no paused cursor")
            self._play()
            frame, self._paused_frame = self._paused_frame, None
            return frame
        p.pause(expected_prepared_generation=self.ticket[1])
        self._check_output()
        status = p.get_prepared_output_status() or {}
        if status.get("generation") != self.ticket[1] or status.get("completion_known") is not True:
            raise RuntimeError("no confirmed source cursor")
        self._paused_frame = status["completed_frames"]
        return self._paused_frame

    def stop(self, binding):
        p = self.player
        if self.ticket is None:
            return p.prepared_generation is None and not p.is_playing()
        if self.ticket[0] != binding or p.prepared_generation not in (None, self.ticket[1]):
            return False
        if p.prepared_generation is not None or (p.output_error and not p.is_playing()):
            try:
                p.stop()
            except Exception:
                return False
        if p.output_error or p.prepared_generation is not None or p.is_playing():
            return False
        self.ticket = None
        with self.cache.state_lock:
            self.cache.active_prepared_generation = None
        # Owner only. EOS, explicit stop, handoff and confirm_stop all
        # converge here before Rust can admit the next output.
        if self.library_store:
            self.library_store.output_retired()
        return True

    def _receipt(self, physical, state, frame, *, ended=False):
        # The prepared generation spans pause, resume and seek. A new run
        # of the same ID is another generation even when PCM was reused.
        queue = state["queue"]
        cursor = queue["cursor"]
        track = queue["rows"][cursor]["track_id"]
        if self._reported_out != physical and frame > 0:
            self._reported_out = physical
            logger.info("TIDAL session OUT generation=%d current_index=%d track_id=%d frames=%d",
                        physical, cursor, track, frame)
        if ended:
            handoff = "error" if state["error"] is not None else (
                "pending" if state["pending"] is not None else "natural")
            logger.info("TIDAL session EOS generation=%d current_index=%d track_id=%d handoff=%s",
                        physical, cursor, track, handoff)

    def observe(self, control, ticket, *, end=False, watchdog=False, lost=False):
        """Only real Source Pages completions advance playback. No timer inference."""
        if not ticket or ticket != self.ticket:
            return
        binding, physical, _ = ticket
        p = self.player
        if lost or physical != p.prepared_generation:
            return control.dispatch("device_lost", *binding)
        if p.output_error or p.prepared_output_failure:
            detail = str(p.prepared_output_failure or p.output_error)
            lost = any(reason in detail for reason in ("device_disconnected", "device_poll_failed",
                                                        "device_output_failed", "device_suspended",
                                                        "status_failed", "device_completion_error"))
            return control.dispatch("device_lost" if lost else "output_failed", *binding)
        status = p.get_prepared_output_status() or {}
        if (status.get("generation") != physical or status.get("actual") != "source-pages"
                or status.get("completion_known") is not True):
            return
        frame = status.get("completed_frames")
        if type(frame) is not int or not 0 <= frame <= self.cache.active_audio.pcm.frames:
            return
        if end or watchdog:
            before = control.snapshot()
            output = before["output"]
            if (frame != self.cache.active_audio.pcm.frames or not output
                    or binding != (output["request_id"], output["generation"])
                    or output["phase"] not in ("loaded", "playing")
                    or (watchdog and p.is_playing()) or not self.stop(binding)):
                return
            result = control.dispatch("watchdog_end" if watchdog else "ended", *binding)
            if self.report_session and result["outcome"] == "applied":
                # The last frame can be the first completion we see. The
                # post-dispatch cursor may already belong to the next track.
                self._receipt(physical, before, frame, ended=True)
            return result
        result = control.dispatch("frames", *binding, frame)
        if self.report_session and self._reported_out != physical and result["outcome"] == "applied":
            self._receipt(physical, result["snapshot"], frame)
        return result


class SessionRemote:
    """Translate validated TIDAL IDs and client guards on the control loop.

    The host owns source eligibility checks. No worker receipts, provider URLs
    or credentials are accepted here. Queue and transport tokens are scoped to
    a fresh epoch on every opening, including restarts within the same process.
    """

    _commands = ("next", "prev", "stop", "pause", "resume", "seek")
    _queue = ("jump", "legacy_jump", "append", "insert_next", "replace", "remove", "reorder", "shuffle")

    def __init__(self, control, io, epoch, *, host=False):
        self.host = host
        self._revoked = False
        self._selection = 0
        self._intent = 0
        self._display = QueueDisplay()
        self.observers = set()
        self._watch_lock = threading.Lock()
        self._watchers = 0
        self._scheduled_detail = None
        self._control, self._io, self._epoch = control, io, epoch

    def attach(self, post):
        self._schedule = post
        self._io._schedule = post
        self._prefetched = None
        cache, player = self._io.cache, self._io.player
        cache._trial_owner = self
        if self.host:
            self._io.title_changed = self._title_changed
        cache.prepare_direct_format = player.can_load_prepared_pcm_format
        player._on_eos_callback = self._end
        player._on_prepared_output_stop = self._failure

    @contextmanager
    def watch_events(self):
        with self._watch_lock:
            self._watchers += 1
        try:
            yield
        finally:
            with self._watch_lock:
                self._watchers -= 1

    def _title_changed(self, key):
        # Never wait for the UI or transfer a worker lease to an observer.
        with self._watch_lock:
            if not self._watchers or self._scheduled_detail == key:
                return
            self._scheduled_detail = key

        def publish():
            with self._watch_lock:
                if self._scheduled_detail != key:
                    return False
                self._scheduled_detail = None
            if not self._control._closing and self._io.authorized():
                state = self._control.snapshot()
                if state["pending"] and state["pending"]["object"] == key:
                    for observer in self.observers:
                        observer(state)
            return False

        self._schedule(publish)

    def _failure(self, player, generation, *, settle=True):
        # The adapter posts this directly to GLib. Only the standalone callback
        # owns publication here; post() and command() settle their whole turn.
        ticket = self._io.ticket
        if player is self._io.player and ticket and ticket[1] == generation:
            result = self.notify(ticket)
            # Until stop is confirmed, the same physical ticket may fire again.
            if settle and result and result["outcome"] == "applied":
                self._settle()
        return False

    def confirm_stop(self, ticket):
        """Retry only the revoked binding. A foreign output is never stopped."""
        self._control._check()
        if self._control.closed or ticket is None or self._io.ticket != ticket:
            return False
        output = self._control.snapshot()["output"]
        if (not output or output["phase"] != "stopping"
                or ticket[0] != (output["request_id"], output["generation"])):
            return False
        if not self._io.stop(ticket[0]):
            return False
        self._control.dispatch("stopped", *ticket[0])
        self._settle()
        return True

    def _reconcile_scope(self):
        if (self.host and not self._revoked and not self._control._closing
                and not self._io.authorized()):
            self._revoked = True
            return self._control.dispatch("relogin")

    def post(self, callback):
        def receive():
            try:
                # A worker can complete while a device fault is queued for GLib.
                # Reconcile the native fault before allowing a handoff to stop A.
                player = self._io.player
                if player.prepared_output_failure or player.output_error:
                    self._failure(player, player.prepared_generation, settle=False)
                self._reconcile_scope()
                callback()
            finally:
                self._settle()
            return False
        self._schedule(receive)

    def _end(self):
        ticket = self._io.ticket
        if ticket:
            self.post(lambda: self.notify(ticket, end=True))
        return False

    def notify(self, ticket, **flags):
        # Relogin retires the ticket. Publish that transition instead of
        # losing its receipt to an observation of the old output.
        revocation = self._reconcile_scope()
        if revocation is not None:
            return revocation
        if not self._control.closed and not self._control._closing:
            return self._io.observe(self._control, ticket, **flags)

    def _settle(self):
        if self._control.closed:
            cache = self._io.cache
            if getattr(cache, "_trial_owner", None) is self:
                self._io.player._on_eos_callback = None
                self._io.player._on_prepared_output_stop = None
                self._io.title_changed = None
                cache._trial_owner = None
            return
        if self._control._closing:
            return
        state = self._control.snapshot()
        if self.host:
            self._display.sync(state)
        for observer in self.observers:
            observer(state)
        if not self._io.authorized():
            return
        output = state["output"]
        if (not output or output["phase"] not in ("loaded", "playing")
                or state["pending"] or state["prefetch"] or state["error"]):
            return
        key = output["request_id"], state["queue"]["version"]
        if self._prefetched != key:
            self._prefetched = key
            self._control.dispatch("prefetch", output["request_id"], output["generation"])

    def shutdown(self):
        """Return a retry ticket only while output retirement is uncertain."""
        self._control.shutdown()
        self._settle()
        if not self._control.closed:
            output = self._control.snapshot()["output"]
            if output and output["phase"] == "stopping":
                return self._io.ticket

    @staticmethod
    def _target(state):
        output = state["output"]
        if output and output["phase"] in ("loaded", "playing", "paused"):
            return 0, output["request_id"], output["generation"]
        if state["pending"]:
            return 1, state["pending"]["request_id"], 0
        error = state["error"]
        if error and error["rejected_load"]:
            return 2, error["request_id"], 0

    def _token(self, target):
        if target:
            return f"{self._epoch}:{target[1]}"

    def _version(self, state):
        queue = state["queue"]
        if not self.host:
            return f"{self._epoch}:{queue['version']}" if queue else None
        # The committed queue can stay unchanged for a whole download. Fence
        # guarded writes across accepted selections, even when that fetch fails.
        for selected in (state["output"], state["pending"], state["error"]):
            if selected:
                self._selection = max(self._selection, selected["request_id"])
        version = queue["version"] if queue else 0
        # Physical progress does not invalidate a rendered queue. Accepted
        # transport changes, failed handoffs and loss of output ownership do.
        target = self._target(state)
        current = target[1] if target else 0
        pending = state["pending"]["request_id"] if state["pending"] else 0
        return f"{self._epoch}:{version}:{self._selection}:{self._intent}:{current}:{pending}"

    def status(self):
        self._control._check()
        self._reconcile_scope()
        self._io.observe(self._control, self._io.ticket)
        if self.host and self._io.ticket and not self._io.player.is_playing():
            self.notify(self._io.ticket, watchdog=True)
        state = self._control.snapshot()
        if self.host:
            self._display.sync(state)
        output, queue = state["output"], state["queue"]
        cursor = queue["cursor"] if queue else -1
        version = self._version(state)
        phase = output["phase"] if output else "idle"
        return {
            "phase": phase, "playing": phase == "playing",
            "playback_target": self._token(self._target(state)),
            "completed_frames": output["completed_frames"] if output else None,
            "queue_index": cursor, "queue_version": version,
            "queue_snapshot": f"{max(0, cursor)}:{version}" if version else None,
            "occurrences": [row["occurrence"] for row in queue["rows"]] if queue else [],
            "tracks": [str(row["track_id"]) for row in queue["rows"]] if queue else [],
            "pending": state["pending"], "error": state["error"],
            "last_skip": state.get("last_skip"),
            "repeat": state["repeat"], "shuffled": bool(queue and queue["shuffled"]),
        }

    def command(self, action, *args, expected_target=None, queue_snapshot=None, append_rows=None):
        self._control._check()
        self._reconcile_scope()
        if self._revoked:
            return {"outcome": "conflict", "http_status": 409}
        if action == "insert_next" and not append_rows:
            return {"outcome": "conflict", "http_status": 409}
        if append_rows is not None and (
                not self.host or action not in ("append", "insert_next") or len(append_rows) != len(args)
                or any(row.get("id") != str(tid) for row, tid in zip(append_rows, args))):
            return {"outcome": "conflict", "http_status": 409}
        result = self._command(action, args, expected_target, queue_snapshot, append_rows)
        if self.host and "snapshot" in result:
            if result["outcome"] == "applied":
                if action in ("pause", "resume", "seek", "stop", "set_repeat"):
                    self._intent += 1
                state = result["snapshot"]
                if action in ("append", "insert_next", "reorder") and state["prefetch"] and state["output"]:
                    # A retained in-flight object is already the attempt for
                    # this revision. Its failure must not trigger a retry.
                    self._prefetched = state["output"]["request_id"], state["queue"]["version"]
                self._display.accepted(action, args, state,
                                       selection=args[0] if args and isinstance(args[0], Selection) else None,
                                       append=append_rows)
            self._version(result["snapshot"])
        if hasattr(self, "_schedule"):
            self._settle()
        return result

    def _command(self, action, args, expected_target, queue_snapshot, append_rows):
        if (action not in ("pause", "stop") and self._io.library
                and not self._io.library.admit_command()):
            return {"outcome": "conflict", "http_status": 409, "error": "library_choice_required"}
        player = self._io.player
        if player.prepared_output_failure or player.output_error:
            self._failure(player, player.prepared_generation, settle=False)
        state = self._control.snapshot()
        if self.host:
            self._display.sync(state)
        target = self._target(state)
        conflict = {"outcome": "conflict", "http_status": 409}
        if action not in ("stop", "pause") and not self._io.authorized():
            return conflict
        if action == "seek" and state["output"]:
            pcm = state["output"]["pcm"]
            if len(args) != 1 or type(args[0]) is not int or not 0 <= args[0] < pcm["frames"]:
                return conflict
        if expected_target is not None and expected_target != self._token(target):
            return conflict
        if self.host and action in ("replace", "restore") and len(args) == 1 and isinstance(args[0], Selection):
            selection = args[0]
            queue = state["queue"]
            cursor = queue["cursor"] if queue else 0
            version = self._version(state)
            if (queue_snapshot != f"{cursor}:{version}"
                    or self._display.enables_disabled(selection.rows)
                    or (selection.expected_version is not None and selection.expected_version != version)
                    or (action == "restore" and (selection.expected_version is None or state["pending"]))):
                return conflict
            if selection.paused:
                if (action != "restore" or target or self._io.ticket
                        or self._io.cache.active is not None or self._io.cache.active_audio is not None
                        or player.prepared_generation is not None or player.is_playing()):
                    return conflict
                return self._control.dispatch("restore_paused", *selection.arguments(state["repeat"]))
            return self._control.dispatch("restore", *selection.arguments(state["repeat"]))
        if action in self._commands:
            if self.host and action == "resume" and queue_snapshot is not None:
                queue = state["queue"]
                cursor = queue["cursor"] if queue else 0
                if (target or state["output"] or state["pending"]
                        or queue_snapshot != f"{cursor}:{self._version(state)}"):
                    return conflict
            if not target:
                # Legacy standby Play names no target. Never reinterpret a
                # stale guarded resume, an error or a stop still in flight.
                if (self.host and action == "resume" and expected_target is None
                        and not state["output"] and not state["pending"] and not state["error"]):
                    queue = state["queue"]
                    if not queue:
                        return {"outcome": "ignored", "http_status": 200, "idle": True}
                    return self._control.dispatch("jump", queue["version"], queue["cursor"], queue["cursor"])
                return conflict
            result = self._control.dispatch("transport", *target, self._commands.index(action), *args)
            if (result["http_status"] == 409 and action in ("pause", "resume")
                    and state["pending"] and state["pending"]["stage"] == "loading"):
                result["error"] = "load_in_progress"
            return result
        if action in self._queue:
            queue = state["queue"]
            if not queue:
                if (self.host and action == "replace"
                        and queue_snapshot == f"0:{self._version(state)}"):
                    return self._control.dispatch("play", *args)
                return conflict
            cursor, version = queue["cursor"], queue["version"]
            if action in ("append", "insert_next") and len(queue["rows"]) + len(args) > 65536:
                return conflict
            if queue_snapshot is not None:
                rendered, _, key = queue_snapshot.partition(":")
                if (not rendered.isascii() or not rendered.isdigit() or len(rendered) > 5
                        or key != self._version(state)):
                    return conflict
                cursor = int(rendered)
            elif action != "legacy_jump":
                return conflict
            if append_rows:
                if not self._display.can_append(append_rows, self, queue):
                    return conflict
                if action == "insert_next" or any(not row.get("playable", True) for row in append_rows):
                    if action == "append":
                        action = "append_flags"
                    args = (len(args), *args, *(int(row.get("playable", True)) for row in append_rows))
            # Dispatch synchronously releases a displaced spare. Commit its
            # display fields only when Rust actually accepts and drops it.
            fields = None
            if self.host and action in ("append", "append_flags", "insert_next", "reorder"):
                fields = self._display.prefetch_fields(self, state["prefetch"])
            result = self._control.dispatch(action, version, cursor, *args)
            if fields and result["outcome"] == "applied" and not result["snapshot"]["prefetch"]:
                self._display.keep_displaced(queue, str(state["prefetch"]["track_id"]), fields)
            return result
        if action == "play":
            if state["queue"] or state["pending"]:
                return conflict
            return self._control.dispatch(action, *args)
        if action == "set_repeat":
            return self._control.dispatch(action, *args)
        raise ValueError("unknown playback command")
