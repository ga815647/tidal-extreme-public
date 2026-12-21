"""Owner-scoped settings for the single audio session. No reboot or transport side effects."""

from concurrent.futures import Future
import re
import sys
import threading

FAVORITE = "/api/settings/tidal-favorite"
STORAGE = "/api/settings/tidal-storage"
USB = "/api/system/usb-urb"
WRITES = {FAVORITE, STORAGE, STORAGE + "/preview", USB}


def error(reason, code=409):
    return code, {"ok": False, "error": reason}


class Settings:
    def __init__(self, service):
        self.service = service
        self.library = threading.Lock()

    def authorized(self):
        s = self.service
        return not (s.probe or s.stopping.is_set() or s.remote._revoked) and s.remote._io.authorized()

    def favorite(self, data):
        s = self.service
        if s.library.status != "legacy" or data.get("type") == "artist" or "owner" in data:
            return s.library.favorite(data)
        if (set(data) != {"type", "id", "favorite", "account"} or data["type"] not in ("track", "album")
                or not isinstance(data["id"], str) or not re.fullmatch("[1-9][0-9]{0,18}", data["id"])
                or type(data["favorite"]) is not bool or not isinstance(data["account"], str)
                or not re.fullmatch("[0-9a-f]{32}", data["account"])):
            return error("invalid_request", 400)
        if not self.library.acquire(blocking=False):
            return error("busy")
        try:
            def matches():
                return (self.authorized() and s.main.APP_INSTANCE.session_host is s
                        and s.library.status == "legacy" and s.remote._io.backend is s.main.APP_INSTANCE.backend
                        and data["account"] == s.main._tidal_library_account_marker())
            if not matches():
                return error("account_changed")
            backend = s.remote._io.backend
            song = data["type"] == "track"
            change = backend.toggle_track_favorite if song else backend.toggle_album_favorite
            try:
                confirmed = change(data["id"], add=data["favorite"])
            except Exception:
                confirmed = False
            if not confirmed:
                return error("favorite_unconfirmed", 502)
            if not matches():
                return error("account_changed")
            s.library.legacy_favorite(data)
            s.main.cache_invalidate("mysongs" if song else "myalbums")
            return 200, dict(ok=True, **data)
        finally:
            self.library.release()

    def storage(self, data, preview):
        keys = {"ram_limit_bytes", "disk_limit_bytes"}
        if "pcm_limit_bytes" in data:
            keys.add("pcm_limit_bytes")
        if not preview:
            keys.add("preview_token")
            token = data.get("preview_token")
            if not isinstance(token, str) or not re.fullmatch("[0-9a-f]{64}", token):
                return error("stale_preview")
        if (set(data) != keys or any(type(data.get(k)) is not int or not 0 <= data[k] <= sys.maxsize
                                   for k in ("ram_limit_bytes", "disk_limit_bytes")) or not data["ram_limit_bytes"]):
            return error("invalid_limits", 400)
        s = self.service
        done = Future()

        def owner():
            if not done.set_running_or_notify_cancel():
                return
            try:
                remote = s.remote
                snap = remote._control.snapshot()
                if (not self.authorized() or remote._io.ticket or snap.get("output") or snap.get("pending")
                        or snap.get("prefetch") or remote._io.cache.session_inputs
                        or remote._control._running or remote._control._waiting
                        or remote._io.transfer and remote._io.transfer.busy):
                    done.set_result(error("playback_active"))
                else:
                    # The owner serializes new selections with this stopped-only disk window.
                    done.set_result(s.main._tidal_storage_update(data, preview=preview))
            except Exception:
                done.set_result(error("save_failed", 503))
        s.remote.post(owner)
        try:
            return done.result(timeout=20)
        except TimeoutError:
            done.cancel()
            return error("unconfirmed", 504)

    def handle(self, req):
        if not req._authorized():
            return error("unauthorized", 403)
        if not self.authorized():
            return error("outside_session")
        try:
            data = req.read_object()
            if req.path == FAVORITE:
                return self.favorite(data)
            if req.path in (STORAGE, STORAGE + "/preview"):
                return self.storage(data, req.path.endswith("/preview"))
            if req.path == USB:
                broker = self.service.main.usb_urb_settings
                if (set(data) != {"profile", "expected_pending_profile"} or not all(
                        isinstance(p, str) and p in broker.PROFILE_CAPS for p in data.values())):
                    return error("invalid_request", 400)
                # The host checks active hardware, requires a matching pending profile
                # under lock and stages next boot. Never grant the remote reboot access.
                result, status = broker.request("save", **data)
                return status, result
        except (ValueError, TypeError, OSError, RecursionError, KeyError):
            return error("invalid_request", 400)
        return error("outside_session")
