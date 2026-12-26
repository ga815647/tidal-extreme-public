"""HTTP protocol for one SessionRemote and its optional loopback listener.

The host seeds a validated queue with remote.command("play", ...) and runs
its GLib loop. Inject server.headers in each client's request function. Close
the listener before shutting down the remote on the owning thread.
"""
from concurrent.futures import Future, TimeoutError
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from hashlib import sha256
import json
import math
import re
import secrets
import threading

from session_queue import (Selection, display_metadata, explicit_albums, fill_display,
                           known_sources, parse_rows, parse_selection, shuffle_order)


def redirect_home(handler, path):
    if path not in ("/", "/ui_web/", "/ui_web/index.html"):
        return False
    handler.send_response(302)
    handler.send_header("Location", "/ui_web/next/index.html")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", "0")
    handler.end_headers()
    return True


def remote_asset(path):
    return re.fullmatch(r"/ui_web/next/(?:[A-Za-z0-9_-]+/)*[A-Za-z0-9_-]+[.][A-Za-z0-9]+", path) is not None


def remote_cache(url, data):
    """The Cache-Control of one of the remote's files, or None."""
    path, _, query = url.partition("?")
    if path in ("/ui_web/next/index.html", "/ui_web/next/pkg/remote-entry.js"):
        return "no-store"
    # The entry names the program's files by their content.
    if path in ("/ui_web/next/pkg/remote.js", "/ui_web/next/pkg/remote_bg.wasm"):
        if re.fullmatch("v=[0-9a-f]{16}", query):
            if query[2:] != sha256(data).hexdigest()[:16]:
                raise ValueError("stale remote asset")
            return "public, max-age=31536000, immutable"
    return None


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _known_tracks(remote, albums=None):
    return {tid: display_metadata(audio) for tid, audio in known_sources(remote, albums).items()}


def _fill_id_rows(remote, tracks):
    """Keep legacy host metadata when a queue was seeded with only IDs."""
    known = _known_tracks(remote, explicit_albums(tracks))
    for row in tracks:
        for key, default in (("title", ""), ("artist", ""), ("cover", ""), ("quality", ""), ("duration", 0)):
            row.setdefault(key, default)
        fill_display(row, known.get(row["id"], {}))


def _queue(remote, status):
    display = remote._display if remote.host and not remote._revoked and remote._io.authorized() else None
    body = _committed_queue(remote, status, display)
    # Snapshot guards and restore always describe the committed queue. Only
    # expand a staged selection on this explicit read, never on /status.
    pending = status["pending"]
    if display and pending and (rows := display.pending_rows(pending)):
        body["pending_queue"] = dict(target=f"{remote._epoch}:{pending['request_id']}",
                                     tracks=rows, queue_length=len(rows), queue_index=pending["cursor"])
    return body


def _committed_queue(remote, status, display):
    if display:
        order = display.order
        if (order is not None and len(order) == len(status["tracks"]) == len(display.rows)
                and all(display.rows[i]["id"] == tid for i, tid in zip(order, status["tracks"]))):
            tracks = [dict(display.rows[i], occurrence=rank)
                      for i, rank in zip(order, status["occurrences"])]
            if tracks and not display.context:
                _fill_id_rows(remote, tracks)
            original = [None] * len(tracks)
            for i, row in zip(order, tracks):
                original[i] = row
            # The current series recorder drops eligibility in clean(). It
            # must refuse this snapshot before taking ownership of the queue.
            supported = (not tracks or bool(display.context)) and all(
                track.get("playable", True) for track in tracks)
            return dict(tracks=tracks, original_tracks=original, visible_order=order,
                        queue_length=len(tracks), queue_index=max(0, status["queue_index"]),
                        queue_version=status["queue_version"], restore_supported=supported, **display.context)
    tracks = [dict(id=tid, source="tidal", occurrence=rank)
              for tid, rank in zip(status["tracks"], status["occurrences"])]
    _fill_id_rows(remote, tracks)
    return {"tracks": tracks, "queue_index": max(0, status["queue_index"]),
            "queue_length": len(tracks), "queue_version": status["queue_version"] or "empty"}


def _status(remote, status):
    """Only project fields used by the clients. Never expose a source URI or grant."""
    pending = status["pending"]
    active = status["phase"] in ("loaded", "playing", "paused")
    preparing = bool(pending and not active)
    track_id = None
    if active:
        track_id = status["tracks"][status["queue_index"]]
    elif preparing:
        track_id = str(pending["track_id"])
    body = {
        "source": "tidal", "playing": False, "current_track_id": track_id,
        "current_track_valid": track_id is not None, "playback_target": status["playback_target"],
        "playback_state": "preparing" if preparing else "error" if status["error"] else "idle",
        "shuffle": status["shuffled"], "repeat": status["repeat"],
        "queue_index": status["queue_index"], "queue_version": status["queue_version"],
        "queue_length": len(status["tracks"]),
        "tidal_memory_pending": preparing, "tidal_memory_preparing": preparing,
        "position": None, "duration": None, "prepared_output": None,
    }
    if remote.host:
        body.update(remote._display.context)
        body["pending_guard_supported"] = True
        body["session_prefetch_receipts"] = True
        if status["phase"] == "stopping":
            body["playback_state"] = "stopping"
    # A may still be playing when another selection fails. Keep the two
    # bounded Rust receipts separate from transport state and command errors.
    for field, receipt in (("failed_selection", status["error"]), ("last_skip", status.get("last_skip"))):
        if receipt:
            body[field] = {"requestId": str(receipt["request_id"]), "trackId": str(receipt["track_id"]),
                           "occurrence": receipt["occurrence"], "reason": receipt["reason"]}
    if pending:
        body["pending"] = {"requestId": str(pending["request_id"]), "trackId": str(pending["track_id"]),
                           "occurrence": pending["occurrence"], "stage": pending["stage"],
                           "autoplay": pending["autoplay"]}
        body["tidal_memory_autoplay"] = pending["autoplay"]
        if remote.host:
            body["pending"].update(index=pending["cursor"],
                                   target=f"{remote._epoch}:{pending['request_id']}")
            known = _known_tracks(remote).get(str(pending["track_id"]), {})
            row, known = remote._display.pending_display(pending, known)
            title = row.get("title") or remote._control.fetching_title(pending) or known.get("title")
            if title:
                body["pending"]["title"] = title
            activity, percent = remote._control.fetching_activity(pending)
            if not activity and pending["stage"] == "downloading":
                activity = "resolve"
            if activity:
                body["pending"]["activity"] = activity
                if activity == "download" and percent is not None:
                    body["pending"]["percent"] = percent
            if preparing:
                for field in ("artist", "artist_id", "album", "album_id", "cover"):
                    value = row.get(field) or known.get(field)
                    if value:
                        body[field] = value
                if title:
                    body["title"] = title
    if not active:
        return body

    io = remote._io
    audio, player = io.cache.active_audio, io.player
    if (not audio or str(audio.selection[0]) != track_id or not io.ticket
            or io.ticket[1] != io.cache.active_prepared_generation):
        body.update(current_track_valid=False, playback_target=None, playback_state="confirming")
        return body
    pcm = audio.pcm
    frame = status["completed_frames"]
    body.update(display_metadata(audio))
    body.update(position=frame / pcm.rate, duration=pcm.frames / pcm.rate,
                output_sample_rate=pcm.rate, output_channels=pcm.channels,
                output_bit_depth=pcm.effective_bit_depth)
    if pcm.source_codec == "AAC":
        quality = {"codec": "AAC", "sample_rate": pcm.source_rate}
        bitrate = getattr(pcm, "source_bitrate_bps", None)
        if type(bitrate) is int and bitrate > 0:
            quality["bitrate_bps"] = bitrate
        body["tidal_source_quality"] = quality
    elif pcm.source_codec in ("FLAC", "ALAC"):
        body["tidal_source_quality"] = {"codec": pcm.source_codec, "bit_depth": pcm.source_bit_depth,
                                        "sample_rate": pcm.source_rate}
    # The Rust cursor survives pause and seek. A cursor by itself (or an old
    # playing phase after the device stopped reporting) is not proof of OUT.
    proof = player.get_prepared_output_status() or {}
    completed = proof.get("completed_frames")
    if (io.ticket[1] == player.prepared_generation == proof.get("generation")
            and proof.get("actual") == "source-pages" and proof.get("completion_known") is True
            and type(completed) is int and frame <= completed <= pcm.frames):
        body["prepared_output"] = {"generation": io.ticket[1], "actual": "source-pages",
                                   "completion_known": True, "completed_frames": frame}
        body["playing"] = (status["playing"] and 0 < frame < pcm.frames
                           and completed < pcm.frames and player.is_playing())
    body["playback_state"] = ("playing" if body["playing"] else
                              "paused" if status["phase"] == "paused" else "confirming")
    return body


class SessionEndpoint:
    """One GLib-owned command and observation endpoint. No listening socket."""

    def __init__(self, remote, timeout):
        self.remote = remote
        self.wait = timeout
        self.stopping = threading.Event()
        # HTTP observation order only. Playback targets and queue guards always
        # come from the same Rust session, including across listener restarts.
        self.epoch = secrets.token_hex(16)
        self.revision = self.seek_revision = 0
        self.changed = threading.Condition()
        self.cursor = None
        self._seeking = False

    def observe(self, state):
        # GLib owns the snapshots. Stream threads only receive revision numbers.
        output = state["output"]
        queue = state["queue"]
        cursor = (queue and (queue["version"], queue["cursor"]), state["pending"],
                  output and (output["request_id"], output["generation"], output["phase"]),
                  state["repeat"], state["error"], state.get("last_skip"),
                  state["pending"] and self.remote._control.fetching_title(state["pending"]),
                  state["pending"] and self.remote._control.fetching_activity(state["pending"]))
        if cursor != self.cursor:
            with self.changed:
                self.cursor = cursor
                self.revision += 1
                if self._seeking:
                    self.seek_revision = self.revision
                self.changed.notify_all()

    def dispatch(self, action, args, guards):
        # GLib thread only. An HTTP timeout never issues a second command.
        remote = self.remote
        if self.stopping.is_set() or remote._control._closing:
            raise RuntimeError("trial closed")
        if not remote.host:
            self.revision += 1
        code = 200
        if action not in ("status", "queue", "session"):
            output = remote._control.snapshot()["output"]
            if (remote.host and output and output["phase"] == "stopping" and action != "stop"):
                return 409, {"ok": False, "error": "stop_unconfirmed"}, {}
            if action == "repeat":
                action = "set_repeat"
                args = ({"off": 2, "all": 1, "one": 0}[remote.status()["repeat"]],)
            if action in ("append", "insert_next", "replace", "restore", "reorder", "remove", "shuffle"):
                before = remote.status()
                if action == "shuffle" and not before["shuffled"]:
                    rows = remote._display.rows or [{}] * len(before["tracks"])
                    args = tuple(shuffle_order(rows, before["queue_index"] + 1))
                if guards.pop("next_edit", False):
                    # A new next position is unsafe during any handoff, even
                    # to an earlier row. Other moves can still edit the tail.
                    pending = before["pending"]
                    if (guards.get("queue_snapshot") != before["queue_snapshot"]
                            or (action == "reorder" and pending and (
                                min(args) <= pending["cursor"] or args[1] == before["queue_index"] + 1))):
                        guards["queue_snapshot"] = None
                elif "queue_snapshot" not in guards:
                    guards["queue_snapshot"] = before["queue_snapshot"]
                if "version" in guards and guards.pop("version") != before["queue_version"]:
                    guards["queue_snapshot"] = None
            if action == "seek":
                output = remote._control.snapshot()["output"]
                if output and output["pcm"]:
                    pcm = output["pcm"]
                    rate, frames = pcm["sample_rate"], pcm["frames"]
                    # Match the exact duration advertised by _status. The
                    # transport rejects frame == frames and all stale targets.
                    position, duration = args[0], frames / rate
                    if position == duration:
                        args = (frames - 1,)
                    elif position > duration:
                        args = (frames,)
                    else:
                        args = (int(position * rate),)
                else:
                    args = (0,)  # No PCM. Rust rejects a seek on an unbound target.
            self._seeking = action == "seek"
            try:
                # A's playback target can remain unchanged while B is
                # superseded by D. Fence autoplay writes on both identities.
                conflict = False
                if "expected_pending_target" in guards:
                    expected = guards.pop("expected_pending_target")
                    snapshot = remote.status()
                    pending = snapshot["pending"]
                    current = f"{remote._epoch}:{pending['request_id']}" if pending else None
                    # A navigation tap can cross the first OUT of the same request.
                    # No other pending request or change of target may pass.
                    started = (action in ("next", "prev") and pending is None and snapshot["playing"]
                               and expected is not None and expected == guards["expected_target"]
                               and expected == snapshot["playback_target"])
                    conflict = expected != current and not started
                if conflict:
                    result = {"http_status": 409}
                else:
                    result = remote.command(action, *args, **guards)
            finally:
                self._seeking = False
            code = result["http_status"]
            if action == "seek" and result["outcome"] == "applied":
                self.seek_revision = self.revision
        status = remote.status()
        if remote.host:
            self.observe(remote._control.snapshot())
        if action == "queue":
            body = _queue(remote, status)
        else:
            body = _status(remote, status)
            if action == "session":
                body["track_id"] = body["current_track_id"]
                body["logged_in"] = remote._io.authorized()
            elif action == "stop" and status["phase"] == "stopping" and code == 200:
                code = 503
                body.update(ok=False, error="stop_unconfirmed")
            elif code == 409:
                body.update(ok=False, error=result.get("error", "playback_target_changed"))
                if action in ("jump", "legacy_jump", "replace", "restore", "append", "insert_next",
                              "remove", "reorder", "shuffle"):
                    body.update(queue_changed=True, error="queue_changed")
            elif action not in ("status", "append", "insert_next", "reorder") and body["playback_state"] == "error":
                body.update(ok=False, error=status["error"]["reason"])
            elif action != "status":
                body.update(ok=True, result="idle" if result.get("idle") else "ok")
                if action in ("replace", "restore") and isinstance(args[0], Selection):
                    # This acknowledges the complete accepted batch. GETs
                    # continue to report the committed queue until load.
                    body["queue_length"] = len(args[0].rows)
                # Updating autoplay on an existing pending selection is not
                # the new-target reload signalled by a resume acknowledgement.
                if action == "resume" and "expected_target" in guards and body["tidal_memory_pending"]:
                    body.pop("tidal_memory_preparing")
                if action in ("next", "prev", "jump", "legacy_jump") and body["tidal_memory_pending"]:
                    body["accepted_target"] = body["playback_target"]
        return code, body, {"X-Srova-Playback-Epoch": self.epoch,
                            "X-Srova-Playback-Revision": str(self.revision),
                            "X-Srova-Playback-Seek-Revision": str(self.seek_revision)}


class SessionRequest:
    """The containing HTTP service supplies request fields and _authorized()."""

    def _guards(self):
        marker = self.headers.get_all("X-Srova-Next-Remote", [])
        proofs = self.headers.get_all("X-Srova-Queue-Snapshot", [])
        if marker not in ([], ["1"]) or len(proofs) > 1:
            raise ValueError
        return bool(marker), ({"queue_snapshot": proofs[0] if proofs else None}
                              if proofs or marker else {})

    def _edit(self, data):
        if not isinstance(data, dict):
            raise ValueError
        marked, guards = self._guards()
        action = self.path.split("/")[-1]
        if action == "insert_next" and not marked:
            raise ValueError
        if marked and action in ("append", "insert_next", "reorder"):
            guards["next_edit"] = True
        if action == "reorder":
            if data.keys() - {"from_index", "to_index", "expected_queue_version"}:
                raise ValueError
            args = data["from_index"], data["to_index"]
            if any(type(i) is not int or not 0 <= i < 65536 for i in args):
                raise ValueError
            if "expected_queue_version" in data:
                guards["version"] = data["expected_queue_version"]
            return action, args, guards

        if action in ("replace", "restore"):
            selection = parse_selection(data, restore=action == "restore")
            if marked and action == "replace" and (
                    not {"context_type", "context_id", "start_index"} <= data.keys()
                    or not selection.context["context_id"]
                    or any(row.get("source") != "tidal" for row in data["tracks"])):
                raise ValueError
            return action, (selection,), guards
        if data.keys() - {"tracks", "expected_queue_version"}:
            raise ValueError
        if "expected_queue_version" in data:
            guards["version"] = data["expected_queue_version"]
        rows = parse_rows(data["tracks"])
        if any(not row.get("playable", True) for row in rows):
            # Mixed appends are a guarded extension. Keep unmarked legacy
            # appends all-playable and reject contradictory eligibility.
            if not marked or not any(row.get("playable", True) for row in rows):
                raise ValueError
            for raw, row in zip(data["tracks"], rows):
                if row.get("playable") is False and (raw.get("playable") is True
                        or raw.get("available") is True or raw.get("unavailable") is False):
                    raise ValueError
        return action, tuple(int(row["id"]) for row in rows), dict(guards, append_rows=rows)

    def _parse(self):
        host = self.server.remote.host
        if "Transfer-Encoding" in self.headers:
            raise ValueError
        if self.command == "POST":
            edit = host and self.path in ("/tidal/queue/replace", "/tidal/queue/restore",
                                          "/tidal/queue/reorder", "/tidal/queue/append",
                                          "/tidal/queue/insert_next")
            if not edit and self.path != "/api/playback/transport":
                return
            if (len(self.headers.get_all("Content-Length", [])) != 1 or
                    not re.fullmatch("[0-9]{1,8}", self.headers["Content-Length"]) or
                    len(self.headers.get_all("Content-Type", [])) != 1 or
                    self.headers.get_content_type() != "application/json"):
                raise ValueError
            length = int(self.headers["Content-Length"])
            if not 0 < length <= (8 * 1024 * 1024 if edit else 1024):
                raise ValueError
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
            if not isinstance(data, dict) or data.get("source", "tidal") != "tidal":
                raise ValueError
            if edit:
                return self._edit(data)
            action, target = data["action"], data["expected_target"]
            if ((action not in ("pause", "resume", "next", "prev", "seek") and not (host and action == "stop"))
                    or not isinstance(target, str) or not 0 < len(target) <= 256):
                raise ValueError
            args = ()
            if action == "seek":
                position = data["position"]
                if type(position) not in (int, float) or not 0 <= position < 2**64:
                    raise ValueError
                args = (position,)
            guards = {"expected_target": target}
            if "expected_pending_target" in data:
                pending = data["expected_pending_target"]
                if not host or action not in ("pause", "resume", "next", "prev", "stop"):
                    raise ValueError
                if pending is not None and (not isinstance(pending, str) or not 0 < len(pending) <= 256):
                    raise ValueError
                guards["expected_pending_target"] = pending
            return action, args, guards
        if host:
            if self.path == "/tidal/resume":
                return "resume", (), self._guards()[1]
            if self.path in ("/session", "/tidal/stop", "/tidal/repeat", "/tidal/shuffle"):
                return self.path.split("/")[-1], (), {}
            if match := re.fullmatch(r"/tidal/play/([1-9][0-9]{0,18})", self.path):
                selection = parse_selection({"tracks": [{"id": match[1]}]})
                return "replace", (selection,), self._guards()[1]
            if match := re.fullmatch(r"/tidal/queue/remove/([0-9]{1,5})", self.path):
                return "remove", (int(match[1]),), self._guards()[1]
        if self.path in ("/status", "/tidal/queue", "/tidal/pause", "/tidal/resume",
                         "/tidal/next", "/tidal/prev"):
            return self.path.split("/")[-1], (), {}
        if match := re.fullmatch(r"/tidal/seek/([0-9]{1,19}(?:\.[0-9]+)?)", self.path):
            return "seek", (float(match[1]),), {}
        if match := re.fullmatch(r"/tidal/queue/jump/([0-9]{1,5})", self.path):
            marker, guards = self._guards()
            # Missing proof for next remote is a conflict, never a legacy jump.
            action = "jump" if marker else "legacy_jump"
            return action, (int(match[1]),), guards

    def _handle(self):
        if not self._authorized():
            return 403, {"ok": False}
        try:
            command = self._parse()
        except (ValueError, KeyError, TypeError, RecursionError, OSError):
            return 400, {"ok": False}
        if command is None:
            return 404, {"ok": False}
        future = Future()
        server = self.server

        def receive():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(server.dispatch(*command))
            except Exception as exc:
                future.set_exception(exc)

        try:
            server.remote.post(receive)
            return future.result(timeout=server.wait)
        except TimeoutError:
            future.cancel()  # Suppress unstarted writes. A running one needs readback.
            return 504, {"ok": False, "error": "unconfirmed"}
        except Exception:
            return 503, {"ok": False, "error": "unconfirmed"}


class _Listener(SessionEndpoint, ThreadingHTTPServer):
    def __init__(self, remote, timeout):
        SessionEndpoint.__init__(self, remote, timeout)
        ThreadingHTTPServer.__init__(self, ("127.0.0.1", 0), _Handler)
        self.host = "127.0.0.1:" + str(self.server_port)
        self.url = "http://" + self.host
        self._authorization = "Bearer " + secrets.token_urlsafe(32)

    @property
    def headers(self):
        return {"Authorization": self._authorization}


class _Handler(SessionRequest, BaseHTTPRequestHandler):
    timeout = 5

    def log_message(self, *args):
        pass  # Do not log request lines or headers.

    def _authorized(self):
        h, server = self.headers, self.server
        return (h.get_all("Host") == [server.host]
                and h.get_all("Origin", []) in ([], [server.url])
                and h.get_all("Sec-Fetch-Site", []) in ([], ["same-origin"], ["none"])
                and len(h.get_all("Authorization", [])) == 1
                and secrets.compare_digest(h["Authorization"].encode("latin1"),
                                           server.headers["Authorization"].encode("ascii")))

    def _reply(self, code, body, headers=None):
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def _events(self):
        server = self.server
        heartbeat_ms = 5000
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        previous = None
        while not server.stopping.is_set():
            with server.changed:
                server.changed.wait_for(lambda: server.stopping.is_set() or previous != server.revision,
                                        timeout=heartbeat_ms / 1000)
                if server.stopping.is_set():
                    break
                kind = ("ready" if previous is None else
                        "change" if previous != server.revision else "heartbeat")
                previous = server.revision
                payload = dict(kind=kind, epoch=server.epoch, seq=previous,
                               seek_revision=server.seek_revision)
                if kind == "ready":
                    payload["heartbeat_ms"] = heartbeat_ms
            self.wfile.write(b"event: cursor\ndata: " + json.dumps(payload).encode() + b"\n\n")
            self.wfile.flush()

    def do_GET(self):
        try:
            if (self.command == "GET" and self.server.remote.host
                    and self.path in ("/api/playback/events", "/api/playback/events?dac=1")
                    and self._authorized()):
                with self.server.remote.watch_events():
                    return self._events()
            self._reply(*self._handle())
        except OSError:
            pass  # Client left before acknowledgement. Never replay.

    do_POST = do_GET


@contextmanager
def listen(remote, timeout):
    remote._control._check()
    if (remote._io.cache._trial_owner is not remote or remote._control._closing
            or not math.isfinite(timeout) or not 0 < timeout <= 6):
        raise ValueError("requires live isolated trial and a bounded timeout")
    with _Listener(remote, timeout) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        if remote.host:
            server.observe(remote._control.snapshot())
            remote.observers.add(server.observe)
        try:
            yield server
        finally:
            remote.observers.discard(server.observe)
            with server.changed:
                server.stopping.set()
                server.changed.notify_all()
            server.shutdown()
            worker.join()
