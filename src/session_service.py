"""Opt-in headless service. One cache, backend, GLib owner and HTTP listener."""
import json
import math
import os
import re
import socket
import threading
import time
from urllib.parse import urlsplit

from session_http import SessionEndpoint, SessionRequest, _unique_fields, redirect_home, remote_asset
from session_settings import Settings, WRITES
from library_edition import SessionLibrary, open_store
from session_login import valid_identity


# Only pass through read-only catalogue, settings, UI and the existing fanout.
# Unknown routes must never reach an independent legacy playback controller.
_READ = frozenset("""
/api/playback/events /api/audio/output /api/audio/devices
/api/version /api/update-status /api/network /api/online-state /api/system/usb-urb
/api/settings/tidal-storage /api/settings/tidal-warp /api/settings/provider-radio
/api/settings/playlist-maintenance /api/settings/automix /api/spotify/status /cache/stats
/tidal/status /tidal/myplaylists /tidal/myalbums /tidal/mysongs /tidal/home /tidal/hires
/tidal/featured /tidal/search /tidal/favorites/ids /tidal/explore/categories
/tidal/explore/category /tidal/explore/playlists /tidal/now-playing-album /now-playing-albums
""".split())
_CATALOG = ("/tidal/artist/", "/tidal/album/", "/tidal/playlist/", "/tidal/mix/",
            "/tidal/radio/artist/", "/tidal/radio/track/", "/tidal/lyrics/")

_WARP = "/api/settings/tidal-warp"


def _warp_command(address, op):
    """The host owns the socket. No paths, service names or commands from HTTP."""
    if op not in ("status", "start", "stop"):
        raise ValueError("invalid proxy operation")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.settimeout(2 if op == "status" else 16)
        channel.connect(address)
        channel.sendall(op.encode("ascii") + b"\n")
        with channel.makefile("rb") as stream:
            raw = stream.readline(1025)
    if not raw.endswith(b"\n") or len(raw) > 1024:
        raise ValueError("missing proxy reply")
    reply = json.loads(raw, object_pairs_hook=_unique_fields)
    if (not isinstance(reply, dict) or any(type(reply.get(k)) is not bool
            for k in ("ok", "running", "ready", "busy")) or reply["ready"] and not reply["running"]):
        raise ValueError("invalid proxy reply")
    return reply


class _Request(SessionRequest):
    def __init__(self, service, handler, path):
        self.server, self.path = service, path
        self.command, self.headers, self.rfile = handler.command, handler.headers, handler.rfile

    def _authorized(self):
        h = self.headers
        host = h.get("Host", "").lower()
        return (bool(host) and len(h.get_all("Host")) == 1
                and h.get_all("Sec-Fetch-Site", []) in ([], ["same-origin"], ["none"])
                and [v.lower() for v in h.get_all("Origin", [])] in ([], ["http://" + host], ["https://" + host]))

    def read_object(self):
        headers = self.headers
        if ("Transfer-Encoding" in headers
                or len(headers.get_all("Content-Length", [])) != 1
                or not re.fullmatch("[0-9]{1,4}", headers["Content-Length"])
                or len(headers.get_all("Content-Type", [])) != 1
                or headers.get_content_type() != "application/json"):
            raise ValueError
        length = int(headers["Content-Length"])
        if not 0 < length <= 1024:
            raise ValueError
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError
        body = json.loads(raw.decode("utf8"), object_pairs_hook=_unique_fields)
        if not isinstance(body, dict):
            raise ValueError
        return body

    def warp_choice(self):
        body = self.read_object()
        if self.path != _WARP or set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            raise ValueError
        return body["enabled"]


def _library_store(app, cache):
    store = open_store(app, cache)
    if getattr(app, "session_link", None) is not None:
        link = app.session_link
        link.library_store = store
        if hasattr(link, "lock"):
            link.library = SessionLibrary(link, store, signed_out=True)
    return store


class Service(SessionEndpoint):
    def __init__(self, remote, main):
        if not remote.host:
            raise ValueError("requires host mode")
        super().__init__(remote, 4.0)
        self.main = main
        self.library_store = remote._io.library_store = _library_store(main.APP_INSTANCE, remote._io.cache)
        self.warp_socket = os.environ.get("SROVA_WARP_CONTROL_SOCKET")
        self._warp_lock = threading.Lock()
        self._warp_running = False
        self.settings = Settings(self)
        self._confirming = None
        self.probe = None
        self.library = remote._io.library = SessionLibrary(self, self.library_store)
        remote._io.report_session = True
        remote._io.backend._session_host_owned = True
        remote._io.claim_output = main._ensure_audio_output_for_playback
        self._renew_waiting = False
        self._renew_job = None
        self._resources_closed = False
        self._disk_timer = self._disk_key = None
        self.observe(remote._control.snapshot())
        remote.observers.add(self.observe)
        self._expiry_source = None
        self._arm_expiry()

    def _arm_expiry(self, *, deadline_only=False):
        renewal = self.remote._io.renewal
        seconds = renewal.remaining_seconds() if renewal else None
        if seconds is None:
            return
        if not deadline_only and not self.probe:
            early = renewal.renew_after()
            if early is not None:
                seconds = min(seconds, early)
        delay = max(1, min(0xFFFFFFFF, math.ceil(seconds * 1000)))
        self._expiry_source = self.main.GLib.timeout_add(delay, self._expire)

    def _current(self):
        app = self.main.APP_INSTANCE
        return (not self.stopping.is_set() and not self.remote._revoked
                and not self.remote._control._closing and app.session_host is self
                and app.backend is self.remote._io.backend)

    def _expire(self):
        self._expiry_source = None
        if not self._current():
            return False
        remote = self.remote
        if remote._reconcile_scope() is not None:
            if self.probe:
                self.probe.cancel()
            remote._settle()
        elif not self.probe and remote._io.renewal.renew_after() == 0:
            # The old deadline remains enforceable even if the worker stalls.
            self._arm_expiry(deadline_only=True)
            self._renew_when_idle()
        else:
            self._arm_expiry()
        return False

    def _renew_when_idle(self):
        control = self.remote._control
        if not self._current() or self._renew_job:
            return False
        if control._running or control._waiting:
            self._renew_waiting = True
            return False
        self._renew_waiting = False
        renewal = self.remote._io.renewal

        def current():
            # Never rotate a grant under a live transfer or decode.
            return self._current() and not control._running and not control._busy

        self._renew_job = control._pool.submit(renewal.renew_idle, current)
        self._renew_job.add_done_callback(lambda _: self.remote._schedule(self._renewed))
        return False

    def _renewed(self):
        job, self._renew_job = self._renew_job, None
        if not self._current():
            return False
        if self.remote._reconcile_scope() is not None:
            self.remote._settle()
        elif self.remote._io.renewal.renew_after():
            # Only a verified rotation moves the deadline. Timeouts retain
            # the original hard stop, with no background retry loop.
            self.main.GLib.source_remove(self._expiry_source)
            self._arm_expiry()
        elif not job.exception() and not job.result():
            self._renew_when_idle()
        return False

    def _cancel_disk_timer(self):
        self._disk_key = None
        if self._disk_timer is not None:
            self.main.GLib.source_remove(self._disk_timer)
            self._disk_timer = None

    def _schedule_disk_offer(self, state):
        """One wake near EOS, only for a deferred, indexed cache hit."""
        out, ahead = state["output"], state["prefetch"]
        if (not ahead or not ahead["ready"] or not out or out["phase"] != "playing"
                or state["pending"] or self.stopping.is_set() or self.probe):
            self._cancel_disk_timer()
            return
        io, control = self.remote._io, self.remote._control
        obj = ahead["object"]
        key = io.ticket, obj
        if self._disk_key == key:
            return
        self._cancel_disk_timer()
        self._disk_key = key
        lease = control._encoded.get(obj)
        if (lease is None or lease.encoded is not None or lease.audio.pcm
                or not lease.audio.grant or not io.cache.disk.contains(lease.audio)):
            return
        pcm = out["pcm"]
        remaining = (pcm["frames"] - out["completed_frames"]) / pcm["sample_rate"]
        if not io.cache.disk_offer_due(io.backend, lease.audio, remaining):
            return

        def prepare():
            if self._disk_key != key:
                return False
            self._disk_timer = None
            if (not self._current() or io.ticket != key[0] or self._renew_job
                    or control._encoded.get(obj) is not lease or not io.authorized()):
                return False
            control.prepare_disk_offer(obj, lease)
            return False

        # The cached native cursor can lag while no browser is watching.
        status = io.player.get_prepared_output_status() or {}
        if (not io.ticket or status.get("generation") != io.ticket[1]
                or status.get("completion_known") is not True or status.get("actual") != "source-pages"):
            return
        frame = status.get("completed_frames")
        if type(frame) is not int or not 0 <= frame < pcm["frames"]:
            return
        left = (pcm["frames"] - frame) / pcm["sample_rate"]
        if left > 0.25:
            # Leave five seconds of margin inside the existing 15 s one-shot lifetime.
            delay = max(1, math.ceil((left - 10) * 1000))
            self._disk_timer = self.main.GLib.timeout_add(delay, prepare)

    def observe(self, state):
        self.library.observe(state, self.remote._io.ticket)
        self._schedule_disk_offer(state)
        if self._renew_waiting and not self.remote._control._running:
            # SessionRemote settles observers before it dispatches prefetch.
            # Wait until that entire owner turn ends, then recheck for work.
            self._renew_waiting = False
            self.remote._schedule(self._renew_when_idle)
        previous = self.revision
        super().observe(state)
        if previous != self.revision:
            output = state["output"]
            active = output and output["phase"] == "playing"
            if output and output["phase"] == "loaded":
                self._first_frame(self.remote._io.ticket)
            else:
                self._confirming = None
            if output and output["phase"] == "stopping" and not self.stopping.is_set():
                self._confirm_stop(self.remote._io.ticket)
            self.main._publish_tidal_playback_change(
                "track-committed" if active else "session", seek=self._seeking)

    def _confirm_stop(self, ticket):
        attempts = 10

        def check():
            nonlocal attempts
            if self.stopping.is_set() or not ticket or ticket != self.remote._io.ticket:
                return False
            attempts -= 1
            return not self.remote.confirm_stop(ticket) and attempts > 0

        self.main.GLib.timeout_add(150, check)

    def _first_frame(self, ticket):
        # A successful play/seek is not proof of OUT. An events-only client
        # may already have read 'confirming' before the first actual frame.
        if ticket is None or self._confirming == ticket:
            return
        self._confirming = ticket
        attempts = 40

        def check():
            nonlocal attempts
            if (self.stopping.is_set() or self._confirming != ticket
                    or self.remote._io.ticket != ticket):
                return False
            self.remote.notify(ticket)
            self.remote._settle()
            attempts -= 1
            return attempts > 0 and self._confirming == ticket

        self.main.GLib.timeout_add(100, check)

    def dispatch(self, action, args, guards):
        if self.probe and action not in ("status", "session", "queue"):
            headers = self.main._playback_status_events.sample().headers()
            if action == "measure":
                return 200, self.probe.snapshot(), headers
            if action == "begin_probe":
                tid, widths, version = args
                status = self.remote.status()
                if (not self.stopping.is_set() and not self.remote._revoked
                        and not status["tracks"] and not status["pending"] and status["phase"] == "idle"
                        and version == status["queue_version"] and self.probe.start(tid, widths)):
                    return 202, {"ok": True}, headers
            else:
                self.probe.cancel()
                if action == "cancel_probe":
                    return 200, {"ok": True}, headers
            return 409, {"ok": False, "error": "comparison_only"}, headers
        if (action not in ("status", "session", "queue", "stop", "pause")
                and not self.library.can_start()):
            headers = self.main._playback_status_events.sample().headers()
            return 409, {"ok": False, "error": "library_choice_required"}, headers
        code, body, _ = super().dispatch(action, args, guards)
        main = self.main
        if action in ("status", "session"):
            audio = main._audio_output_state()
            audio.pop("playing")  # Only confirmed completions prove playback.
            body.update(audio)
            logged_in = not self.remote._revoked and self.remote._io.authorized()
            body.update(running=True, session_host=True, logged_in=logged_in,
                        library_can_start=logged_in and self.library.can_start(),
                        library_status=self.library.status,
                        library_owner=self.library.owner if logged_in else "",
                        tidal_library_account=main._tidal_library_account_marker() if logged_in else "",
                        tidal_memory_transfer=self.remote._io.cache.progress())
            if self.library_store and self.library_store.warning:
                body["library_warning"] = self.library_store.warning
            sync = getattr(getattr(main.APP_INSTANCE, "session_link", None), "account_sync", None)
            if sync:
                body["account_sync"] = sync
            body["comparison_only"] = self.probe is not None
            body["session_settings"] = 1 if self.probe is None else 0
            if self.remote._io.transfer:
                body["dash_width"] = self.remote._io.transfer.width
            if self.remote._io.renewal:
                body["tidal_expiry_band"] = self.remote._io.renewal.expiry_band()
            quality = body.get("tidal_source_quality") or {}
            body.update(sample_rate=quality.get("sample_rate"), bit_depth=quality.get("bit_depth"),
                        codec=quality.get("codec"))
        cursor = main._playback_status_events.sample()
        if action == "status":
            body["dac_availability"] = main._status_dac_availability(body, cursor)
        return code, body, cursor.headers()

    def _manual_warp(self, req):
        if not req._authorized():
            return 403, {"ok": False, "error": "unauthorized"}
        try:
            choice = req.warp_choice() if req.command == "POST" else None
        except (ValueError, OSError, RecursionError):
            return 400, {"ok": False, "error": "invalid_request"}
        if (self.probe or self.stopping.is_set() or self.remote._revoked
                or not self.remote._io.authorized()):
            return 409, {"ok": False, "error": "outside_session"}
        if not self._warp_lock.acquire(blocking=False):
            return 409, {"ok": False, "error": "warp_busy"}
        try:
            if self.stopping.is_set():
                return 409, {"ok": False, "error": "outside_session"}
            state = self._switch_warp(choice)
            enabled = self.remote._io.transfer.route == "warp"
            return 200, dict(ok=True, manual=True, available=True, enabled=enabled,
                             route="warp_preferred" if enabled else "direct",
                             running=state["running"], ready=state["ready"])
        except BlockingIOError:
            return 409, {"ok": False, "error": "warp_busy"}
        except (ValueError, RuntimeError, OSError):
            return 503, {"ok": False, "error": "warp_unavailable"}
        finally:
            self._warp_lock.release()

    def _broker(self, op):
        # A refused stop leaves the transfer direct but the proxy running.
        state = _warp_command(self.warp_socket, op)
        self._warp_running = state["running"]
        return state

    def needs_warp_stop(self):
        """Called with _warp_lock on the request thread, never block GLib on IPC."""
        if not self.warp_socket:
            return False
        if self.remote._io.transfer.route == "warp":
            return True
        try:
            self._broker("status")
        except (ValueError, RuntimeError, OSError):
            # An absent broker alone must not strand a direct-only installation.
            pass
        return self._warp_running

    def _switch_warp(self, choice):
        transfer = self.remote._io.transfer
        if choice is None:
            state = self._broker("status")
            if not state["ok"]:
                raise RuntimeError("could not read proxy state")
            return state
        if transfer.busy:
            raise BlockingIOError
        if choice:
            try:
                state = self._broker("start")
                if (not state["ok"] or not state["ready"] or self.stopping.is_set()
                        or self.remote._revoked or not self.remote._io.authorized()):
                    raise RuntimeError("proxy unavailable")
                # A new request may have started while the service came up.
                transfer.select_warp(True)
            except (ValueError, RuntimeError, OSError):
                if transfer.route == "direct":
                    self._broker("stop")
                raise
            self.main.tidal_memory.media_proxy_enabled = True
        else:
            # Retire old pooled sockets before asking the broker to stop.
            # A refused stop leaves downloads direct and can be retried.
            transfer.select_warp(False)
            self.main.tidal_memory.media_proxy_enabled = False
            state = self._broker("stop")
            if state["busy"]:
                raise BlockingIOError
            if not state["ok"] or state["running"]:
                raise RuntimeError("proxy still running")
        return state

    def handle(self, handler):
        path = urlsplit(handler.path).path
        if handler.path in SessionLibrary.paths:
            return library_request(self, handler)
        if handler.command == "POST" and handler.path in WRITES:
            handler.connection.settimeout(5)
            code, body = self.settings.handle(_Request(self, handler, handler.path))
            handler._send_json(body, no_store=True, status=code)
            return True
        if self.warp_socket and path == _WARP and handler.command in ("GET", "POST"):
            handler.connection.settimeout(5)
            code, body = self._manual_warp(_Request(self, handler, handler.path))
            handler._send_json(body, no_store=True, status=code)
            return True
        if handler.command == "GET":
            if handler.path == "/api/settings/tidal-login/account":
                from session_login import account_details
                code, body = account_details(self, _Request(self, handler, path))
                handler._send_json(body, no_store=True, status=code)
                return True
            if redirect_home(handler, path):
                return True
            if remote_asset(path):
                return False
            if path in _READ or path.startswith(_CATALOG):
                if path.startswith("/tidal/") or path == "/now-playing-albums":
                    if self.remote._revoked or not self.remote._io.authorized():
                        if path == "/tidal/status":
                            handler._send_json(dict(logged_in=False, tidal_username="",
                                                    tidal_library_account="", tidal_online=False,
                                                    offline=True), no_store=True)
                        else:
                            handler._send_json({"error": "session_revoked"}, status=409, no_store=True)
                        return True
                if path == "/tidal/favorites/ids":
                    if not _Request(self, handler, path)._authorized():
                        handler._send_json({"error": "unauthorized"}, status=403, no_store=True)
                        return True
                    backend = self.remote._io.backend
                    marker = self.main._tidal_library_account_marker()
                    ids = self.library.favorite_ids()
                    if (not marker or backend is not self.main.APP_INSTANCE.backend
                            or marker != self.main._tidal_library_account_marker()
                            or not self.settings.authorized()):
                        handler._send_json({"error": "account_changed"}, status=409, no_store=True)
                    else:
                        handler._send_json(ids, no_store=True, headers={"X-Tidal-Library-Account": marker})
                    return True
                if path == "/api/playback/events":
                    with self.remote.watch_events():
                        handler._serve_playback_events()
                    return True
                return False
        handler.connection.settimeout(5)
        if self.probe:
            import session_probe
            if path == session_probe.PATH:
                code, body, *headers = session_probe.Request(self, handler)._handle()
                handler._send_json(body, no_store=True, status=code, headers=headers[0] if headers else None)
                return True
        if (handler.command in ("GET", "POST") and
                (path.startswith(("/tidal/", "/api/playback/")) or path in ("/status", "/session"))):
            # Legacy read clients sometimes supply a cache buster. Writes stay exact.
            raw = path if path in ("/status", "/session", "/tidal/queue") else handler.path
            code, body, *headers = _Request(self, handler, raw)._handle()
            if code != 404:
                handler._send_json(body, no_store=True, status=code, headers=headers[0] if headers else None)
                return True
        handler._send_json({"ok": False, "error": "outside_session"}, status=409, no_store=True)
        return True

    def device_lost(self):
        remote = self.remote
        ticket = remote._io.ticket
        if ticket:
            remote.notify(ticket, lost=True)
            remote._settle()
        elif not self.stopping.is_set() and remote._control.snapshot()["pending"]:
            # Between outputs there is no physical binding for DeviceLost.
            # Retire the selection so a later reconnect cannot start it.
            remote.command("stop")
        if not remote._io.ticket:
            player = remote._io.player
            player.exclusive_lock_mode = False
            player.bit_perfect_mode = False
            player.active_rate_switch = False
        self.main._dac_availability_watch.invalidate()
        self.main._publish_tidal_playback_change("output-lost")

    def detach(self):
        self.stopping.set()
        self._cancel_disk_timer()
        if self._expiry_source is not None:
            self.main.GLib.source_remove(self._expiry_source)
            self._expiry_source = None
        self.remote._io.report_session = False
        self.remote.observers.discard(self.observe)

    def begin_shutdown(self):
        self.detach()
        remote = self.remote
        if self.probe:
            self.probe.cancel()
            self.probe.wait(15)
        return remote.shutdown()

    def shutdown_complete(self, ticket):
        remote = self.remote
        if ticket and not remote._control.closed:
            remote.confirm_stop(ticket)
        if not remote._control.closed:
            return False
        if self._renew_job and not self._renew_job.done():
            return False
        if not getattr(self, "_resources_closed", False):
            if remote._io.renewal:
                remote._io.renewal.close()
            if remote._io.transfer:
                remote._io.transfer.close()
            self._resources_closed = True
        if getattr(self, "library_store", None) is not None:
            self.library_store.flush()
            if self.library_store.dirty:
                raise RuntimeError(self.library_store.warning or "收藏尚未寫入裝置")
        return True

    def shutdown(self):
        ticket = self.begin_shutdown()
        context = self.main.GLib.MainContext.default()
        deadline = time.monotonic() + 8
        while not self.shutdown_complete(ticket):
            if time.monotonic() >= deadline:
                raise RuntimeError("could not confirm playback shutdown")
            if not context.iteration(False):
                time.sleep(.01)


def _route(main):
    state = main._tidal_warp_state()
    if state["route"] == "warp_preferred" and state["available"] and state["enabled"]:
        return "warp"
    if state["route"] == "direct" and not state["enabled"]:
        return "direct"
    raise RuntimeError("ambiguous media route")


def bootstrap(main):
    from session_login import DeviceLink
    from tidal_memory import ResolutionScope
    app = main.APP_INSTANCE
    link = app.session_link = DeviceLink(main, start)
    if os.environ.get("SROVA_SESSION_PROBE", "0") == "0" and main._tidal_ram.ram_daily:
        scope = ResolutionScope.capture(app.backend) if valid_identity(app.backend) else None
        if not scope or not scope.shareable():
            if scope:
                # A valid account without a usable token still needs an
                # explicit release before linking a different account.
                link.identity = (scope.account, scope.market)
            _library_store(app, main._tidal_ram)
            app.session_host = link
            return link
    return start(main)


def library_request(host, handler):
    handler.connection.settimeout(5)
    status, body = host.library.handle(_Request(host, handler, handler.path))
    handler._send_json(body, status=status, no_store=True)
    return True


def login_request(link, handler):
    handler.connection.settimeout(5)
    status, body = link.command(_Request(None, handler, handler.path))
    handler._send_json(body, status=status, no_store=True)
    return True


def start(main, login=None):
    """Called before any daily queue, EOS hook or HTTP listener is installed."""
    from _rust.transfer import RustTransfer
    from session_renewal import Renewal
    from tidal_memory import ResolutionScope
    app, cache = main.APP_INSTANCE, main._tidal_ram
    player, backend = app.player, app.backend
    if (not cache.ram_daily or not valid_identity(backend) or not ResolutionScope.capture(backend).shareable()
            or getattr(player, "_on_eos_callback", None) != app.on_next_track
            or getattr(player, "_on_prepared_output_stop", None) or getattr(cache, "_trial_owner", None)
            or getattr(app, "session_host", None) is not login):
        raise RuntimeError("requires a fresh authenticated RAM session")
    prefs = main._playback_output_preferences()
    if prefs["mode"] != "source-pages" or not player.set_prepared_output_config(
            prefs["mode"], prefs["buffer_ms"], prefs["period_ms"]):
        raise RuntimeError("requires Source Pages")
    route = _route(main)
    proxy = "socks5h://127.0.0.1:40181" if route == "warp" else None
    width = os.environ.get("SROVA_SESSION_WIDTH", "3")
    compare = os.environ.get("SROVA_SESSION_PROBE", "0")
    if os.environ.get("SROVA_WARP_CONTROL_SOCKET") and (route != "direct" or compare != "0"):
        raise RuntimeError("manual WARP requires an initially direct playback service")
    if width not in ("3", "4", "6") or compare not in ("0", "1"):
        raise RuntimeError("invalid transfer configuration")
    transfer = RustTransfer(player._rust.lib, route=route, proxy=proxy, width=int(width))
    remote = None
    try:
        remote = main._new_session_owner(cache, backend, player, post=main.GLib.idle_add,
                                         host=True, transfer=transfer)
        remote._io.renewal = Renewal(remote._io)
        service = Service(remote, main)
        if compare == "1":
            from session_probe import Probe
            service.probe = Probe(remote._io, lambda: _route(main))
    except BaseException:
        if remote is not None:
            if remote._io.renewal:
                remote._io.renewal.close()
            remote.shutdown()
        transfer.close()
        raise
    try:
        if login is not None:
            service.library.login(reauthorize=login.identity is not None)
            backend.save_session()
        else:
            service.library.restore_login()
    except Exception:
        service.shutdown()
        raise
    app.session_host = service
    return service
