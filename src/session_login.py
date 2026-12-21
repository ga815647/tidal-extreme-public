"""A device link recovers a signed-out host. No bearer or refresh data crosses HTTP."""
from concurrent.futures import Future, ThreadPoolExecutor
import os
import re
import secrets
import socket
import threading
import time
from urllib.parse import urlsplit

from library_gateway import account_key
from session_http import redirect_home, remote_asset
from session_settings import error

BASE = "/api/settings/tidal-login/"


def valid_identity(backend):
    """Check the SDK values before ResolutionScope normalizes account and market."""
    session = getattr(backend, "session", None)
    user = getattr(session, "user", None)
    market = getattr(session, "country_code", None)
    return bool(account_key(getattr(user, "id", None)) and isinstance(market, str)
                and re.fullmatch("[A-Z]{2}", market))


def account_details(service, req):
    """Read only the bound profile, without another SDK login check."""
    if not req._authorized():
        return error("unauthorized", 403)
    app = service.main.APP_INSTANCE
    if (service.probe or app.session_host is not service or service.remote._io.backend is not app.backend):
        return error("outside_session")
    if not service.settings.authorized():
        # The SDK may have cleared its user. Only the pinned, opaque handles
        # of this owner may be used for an explicit logout.
        return 200, dict(ok=True, display="", account=service.library.marker,
                         owner=service.library.owner, revoked=True)
    user = getattr(app.backend.session, "user", None)
    display = ""
    for name in ("username", "email", "first_name"):
        value = getattr(user, name, None)
        if isinstance(value, str) and value.strip():
            display = value.strip()
            break
    marker = service.main._tidal_library_account_marker()
    if not marker or service is not app.session_host or service.stopping.is_set():
        return error("account_changed")
    return 200, dict(ok=True, display=display, account=marker, owner=service.remote._epoch)


class DeviceLink:
    def __init__(self, main, start):
        self.main, self.start = main, start
        self.lock = threading.Lock()
        self.attempt = None
        self.closed = False
        self.identity = None
        self.cleanup = None
        self._pending_files = {}
        self._sync_socket = os.environ.get("SROVA_ACCOUNT_SYNC_SOCKET")
        self._worker = ThreadPoolExecutor(max_workers=1) if self._sync_socket else None
        self.account_sync = None
        self.library = None

    def _sync(self, command):
        # Only committed, explicit changes enter this single worker. The next
        # credential mutation waits for the reply, never for an automatic retry.
        if self._worker is None:
            return
        self.account_sync = "pending"
        try:
            self._worker.submit(self._send_sync, command)
        except RuntimeError:
            self.account_sync = "failed"

    def _send_sync(self, command):
        result = "failed"
        try:
            deadline = time.monotonic() + 15
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
                channel.settimeout(15)
                channel.connect(self._sync_socket)
                channel.settimeout(max(0, deadline - time.monotonic()))
                channel.sendall(command)
                reply = b""
                while len(reply) < 6 and b"\n" not in reply:
                    channel.settimeout(max(0, deadline - time.monotonic()))
                    block = channel.recv(6 - len(reply))
                    if not block:
                        break
                    reply += block
                if reply == b"ok\n":
                    result = None
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            self.account_sync = result
            if not self.closed:
                self.main._publish_tidal_playback_change("account-sync")

    def available(self):
        owner = self.main.APP_INSTANCE.session_host
        return not self.closed and (owner is self or (
            not owner.probe and owner.remote._revoked and not owner.stopping.is_set()
            and not owner.remote._io.ticket))

    def begin(self):
        # A failed removal must be retried before issuing a replacement login.
        if self.cleanup is not None and (self.main.APP_INSTANCE.session_host is not self
                                         or not self._clear_credentials(retry=True)):
            return error("logout_failed", 503)
        if self.attempt:
            if time.monotonic() < self.attempt[0]:
                return error("link_pending")
            self.attempt[3].cancel()
            self.attempt = None
        # Do not call start_oauth on the active backend. It replaces its SDK session.
        candidate = type(self.main.APP_INSTANCE.backend)()
        candidate._session_host_owned = True
        result = candidate.start_oauth()
        url, code = urlsplit(result["url"]), result["user_code"]
        if (url.scheme != "https" or url.netloc not in ("link.tidal.com", "tidal.com", "listen.tidal.com")
                or not re.fullmatch("[A-Za-z0-9-]{4,16}", code)):
            result["future"].cancel()
            return error("invalid_link", 502)
        key = secrets.token_urlsafe(24)
        self.attempt = (time.monotonic() + 600, key, candidate, result["future"])
        return 200, dict(ok=True, attempt=key, code=code)

    def poll(self, key, cancel):
        if not self.attempt or not isinstance(key, str) or key != self.attempt[1]:
            return error("link_expired")
        deadline, _, candidate, task = self.attempt
        if cancel or time.monotonic() >= deadline:
            self.attempt = None
            task.cancel()
            return (200, {"ok": True}) if cancel else error("link_expired")
        if self.account_sync == "pending" or not task.done():
            return 200, {"ok": True, "pending": True}
        self.attempt = None
        task.result()
        if not candidate.session.check_login() or not candidate.session.user:
            return error("unconfirmed", 502)
        candidate.user = candidate.session.user
        candidate._tune_http_pool()
        candidate._apply_global_config()
        from tidal_memory import ResolutionScope
        app = self.main.APP_INSTANCE
        # A revoked SDK may have already cleared session.user. Use the bound
        # owner and retain its identity across a failed save and owner teardown.
        old = (app.session_host.remote._io._scope if app.session_host is not self
               else ResolutionScope.capture(app.backend))
        if self.identity is None and old.account and (app.session_host is not self or valid_identity(app.backend)):
            self.identity = (old.account, old.market)
        new = ResolutionScope.capture(candidate)
        if (not new.shareable() or not valid_identity(candidate)
                or self.identity and self.identity != (new.account, new.market)
                or self.library and not self.library.matches(new)):
            return error("different_account")
        if self.identity:
            candidate._library_policy = getattr(app.backend, "_library_policy", None)
        result = Future()

        def apply():
            if not result.set_running_or_notify_cancel():
                return False
            try:
                result.set_result(self.install(candidate))
            except Exception:
                result.set_result(error("link_failed", 503))
            return False
        self.main.GLib.idle_add(apply)
        try:
            return result.result(timeout=12)
        except TimeoutError:
            result.cancel()
            return error("unconfirmed", 504)

    def install(self, candidate):
        """GLib only. A revoked owner must be retired before binding a new scope."""
        app = self.main.APP_INSTANCE
        if not self.available() or self.account_sync == "pending":
            return error("busy")
        previous = app.session_host
        if previous is not self:
            if not previous.settings.library.acquire(blocking=False):
                return error("busy")
            try:
                previous.shutdown()
            finally:
                previous.settings.library.release()
        app.session_host = self
        app.player._on_eos_callback = app.on_next_track
        old_backend = app.backend
        app.backend = candidate
        try:
            self.start(self.main, login=self)
        except Exception:
            app.session_host = self
            app.backend = old_backend
            if self.library:
                self.library._restore()
            raise
        # Only an explicit collection entry reads the provider's library.
        self._sync(b"login\n")
        for notify in (self.main.cache_invalidate,
                       lambda: self.main._publish_tidal_playback_change("sign-in")):
            try:
                notify()
            except Exception:
                pass
        return 200, {"ok": True, "logged_in": True}

    def sign_out(self, req):
        app = self.main.APP_INSTANCE
        owner = app.session_host
        if (self.closed or self.attempt or owner is self and
                (not self.library or self.library.status != "reauth_required")
                or owner is not self and owner.probe):
            return error("outside_session")
        try:
            body = req.read_object()
        except (ValueError, OSError, RecursionError):
            return error("invalid_request", 400)
        if (set(body) != {"account", "owner"} or
                not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{32}", v) for v in body.values())):
            return error("invalid_request", 400)
        if owner is self:
            if body["account"] != self.library.marker or body["owner"] != self.library.owner:
                return error("account_changed")
            if self.account_sync == "pending":
                return error("busy")
            retry = self.cleanup is not None
            if not retry:
                self.cleanup = app.backend
            if not self._clear_credentials(retry=retry):
                return error("logout_failed", 503)
            self.main.cache_invalidate()
            self.main._publish_tidal_playback_change("sign-out")
            return 200, {"ok": True, "logged_in": False}
        if not owner._warp_lock.acquire(blocking=False):
            return error("busy")
        done = Future()
        done.add_done_callback(lambda _: owner._warp_lock.release())

        def apply():
            if not done.set_running_or_notify_cancel():
                return False
            try:
                library = getattr(owner, "library", None)
                marker = library.marker if library else self.main._tidal_library_account_marker()
                if (self.closed or owner is not app.session_host
                        or owner.remote._io.backend is not app.backend
                        or body["owner"] != owner.remote._epoch or body["account"] != marker
                        or library and not library.same_owner()
                        or owner.settings.authorized() and marker != self.main._tidal_library_account_marker()
                        or owner.stopping.is_set() and not getattr(owner, "_resources_closed", False)):
                    done.set_result(error("account_changed"))
                elif self.account_sync == "pending":
                    done.set_result(error("busy"))
                elif needs_stop:
                    done.set_result(error("disable_warp"))
                elif not owner.settings.library.acquire(blocking=False):
                    done.set_result(error("busy"))
                else:
                    try:
                        # Detach under both locks. Later writes recheck stopping.
                        self._retire(owner, done)
                    finally:
                        owner.settings.library.release()
            except Exception:
                done.set_result(error("logout_failed", 503))
            return False

        try:
            needs_stop = owner.needs_warp_stop()
            self.main.GLib.idle_add(apply)
        except Exception:
            done.cancel()
            raise
        try:
            return done.result(timeout=12)
        except TimeoutError:
            done.cancel()
            return error("unconfirmed", 504)

    def _retire(self, owner, done):
        # Once shutdown starts, an HTTP timeout cannot cancel it. Continue
        # draining on GLib without a nested loop or releasing a live output.
        app = self.main.APP_INSTANCE
        backend = app.backend
        ticket = None if owner.stopping.is_set() else owner.begin_shutdown()

        def finish():
            try:
                if self.closed or app.session_host is not owner or app.backend is not backend:
                    done.set_result(error("account_changed"))
                elif not owner.shutdown_complete(ticket):
                    return True
                else:
                    app.player._on_eos_callback = app.on_next_track
                    self.cleanup = backend
                    cleared = self._clear_credentials()
                    app.session_host = self
                    if not cleared and self.library:
                        self.library._restore()
                    self.main.cache_invalidate()
                    self.main._publish_tidal_playback_change("sign-out")
                    done.set_result((200, {"ok": True, "logged_in": False}) if cleared
                                    else error("logout_failed", 503))
            except Exception:
                done.set_result(error("logout_failed", 503))
            return False

        if finish():
            self.main.GLib.timeout_add(150, finish)

    @staticmethod
    def _credentials(backend):
        files = {}
        for name in ("token_file", "legacy_token_file"):
            path = getattr(backend, name, None)
            if path:
                try:
                    stat = os.lstat(path)
                except FileNotFoundError:
                    continue
                files[path] = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        return files

    def _clear_credentials(self, retry=False):
        backend = self.cleanup
        if backend is not self.main.APP_INSTANCE.backend:
            return False
        try:
            # Never replay logout against a replacement file at the same path.
            files = self._credentials(backend)
            if retry and not files.items() <= self._pending_files.items():
                return False
            self._pending_files = files
            backend.logout()
            if self._credentials(backend):
                return False
            if self.library:
                self.library.unbind()
            self.identity = None
        except Exception:
            return False
        self.cleanup = None
        self._pending_files = {}
        self._sync(b"logout\n")
        return True

    def command(self, req):
        if not req._authorized():
            return error("unauthorized", 403)
        if not self.lock.acquire(blocking=False):
            return error("busy")
        try:
            if req.path == BASE+"logout":
                return self.sign_out(req)
            if not self.available():
                return error("already_connected")
            try:
                data = req.read_object()
            except (ValueError, OSError, RecursionError):
                return error("invalid_request", 400)
            if req.path == BASE + "start" and not data:
                return self.begin()
            if req.path in (BASE+"poll", BASE+"cancel") and set(data) == {"attempt"}:
                return self.poll(data["attempt"], req.path == BASE+"cancel")
            return error("invalid_request", 400)
        except Exception:
            return error("link_failed", 503)
        finally:
            self.lock.release()

    def handle(self, handler):
        """Signed out at boot. Only serve the remote and its sign-in status."""
        path = urlsplit(handler.path).path
        if self.library:
            from session_service import library_request
            if handler.path in self.library.paths:
                return library_request(self, handler)
        if handler.command == "GET":
            if redirect_home(handler, path):
                return True
            if remote_asset(path):
                return False
            if path in ("/status", "/session", "/tidal/status"):
                headers = self.main._playback_status_events.sample().headers()
                body = dict(session_host=True, session_settings=1, logged_in=False,
                            tidal_library_account="", playback_state="idle", playing=False)
                if self.library and self.library_store and (warning := self.library_store.warning):
                    body["library_warning"] = warning
                sync = self.account_sync
                if sync:
                    body["account_sync"] = sync
                if self.cleanup is not None:
                    body["logout_failed"] = True
                handler._send_json(body, no_store=True, headers=headers)
                return True
        handler._send_json({"ok": False, "error": "login_required"}, no_store=True, status=409)
        return True

    def device_lost(self):
        pass

    def shutdown(self):
        self.closed = True
        if self.library and self.library_store and self.main.APP_INSTANCE.session_host is self:
            self.library_store.flush()
            if self.library_store.dirty:
                raise RuntimeError(self.library_store.warning or "收藏尚未寫入裝置")
        if self._worker is not None:
            self._worker.shutdown(wait=False)
        if self.attempt:
            self.attempt[3].cancel()
            self.attempt = None
