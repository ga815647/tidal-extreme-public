"""Worker-only, verified renewal of the host's existing tidalapi login."""
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
from threading import RLock
from uuid import UUID

import tidalapi
from requests.exceptions import ConnectionError as RequestConnectionError, Timeout
from tidalapi.request import Requests
from urllib3.exceptions import ReadTimeoutError

from tidal_memory import ResolutionScope

_MARGIN = 15 * 60


def _seconds(expiry):
    if not isinstance(expiry, datetime):
        return None
    now = datetime.now(timezone.utc)
    if expiry.tzinfo is None:  # tidalapi 0.8.11 stores naive UTC.
        now = now.replace(tzinfo=None)
    return (expiry - now).total_seconds()


def _digest(value):
    return sha256(value.encode()).digest() if type(value) is str and value.strip() else None


def _session_id(value):
    if type(value) is not str:
        return False
    try:
        parsed = UUID(value)
        return bool(parsed.int) and str(parsed) == value.lower()
    except ValueError:
        return False


class _Unavailable(RuntimeError):
    """A transport failure does not establish revocation of the old bearer."""


class _NoRedirects:
    """Reuse the SDK pool without forwarding either credential to a redirect."""
    __slots__ = ("_pool",)

    def __init__(self, pool):
        self._pool = pool

    @staticmethod
    def _direct(send, *args, **kwargs):
        kwargs.update(allow_redirects=False, stream=True)
        try:
            response = send(*args, **kwargs)
        except (Timeout, TimeoutError) as error:
            if getattr(error, "response", None) is not None:
                raise  # A timeout with a provider reply is not a pure interruption.
            raise _Unavailable from None
        # Inspect status before consuming the body. A stalled 401/403 must
        # never look like a transport timeout. Only buffered bytes leave here.
        with response:
            if response.history or "WWW-Authenticate" in response.headers:
                raise ValueError("unexpected renewal challenge or redirect")
            if response.status_code == 200:
                try:
                    _ = response.content
                except RequestConnectionError as error:
                    # requests.iter_content wraps urllib3's read timeout.
                    if (type(error) is RequestConnectionError and error.response is None
                            and len(error.args) == 1 and isinstance(error.args[0], ReadTimeoutError)):
                        raise _Unavailable from None
                    raise
                return response
            if response.status_code != 503:
                raise ValueError("renewal denied")
            # Some gateways return an empty or HTML 503. Do not mask an
            # authentication challenge, OAuth denial or SDK expiry signal.
            try:
                body = response.json()
            except ValueError:
                body = {}
            if (isinstance(body, dict)
                    and body.get("error") in (None, "temporarily_unavailable", "server_error")
                    and body.get("status") in (None, 503, "503")
                    and body.get("statusCode") in (None, 503, "503")
                    and not body.get("userMessage", "").startswith("The token has expired.")
                    and not {"access_token", "userId", "countryCode", "sessionId"}.intersection(body)):
                raise _Unavailable
            raise ValueError("renewal denied")

    def post(self, *args, **kwargs):
        return self._direct(self._pool.post, *args, **kwargs)

    def request(self, *args, **kwargs):
        return self._direct(self._pool.request, *args, **kwargs)


class _Staged:
    """Only the fields used by 0.8.11 token_refresh and Requests.

    Do not supply a sessionId, country or refresh token for the identity
    request. The provider must identify the new bearer independently and
    the SDK must not retry it via an implicit token_refresh.
    """
    __slots__ = ("config", "is_pkce", "request_session", "access_token", "expiry_time", "token_type")
    session_id = country_code = refresh_token = None

    def __init__(self, session):
        self.config = session.config
        self.is_pkce = session.is_pkce
        self.request_session = _NoRedirects(session.request_session)


class _Cancelled(RuntimeError):
    pass


class Renewal:
    """One instance per service lifetime. No network operations under _lock."""

    def __init__(self, io):
        self._lock = RLock()
        self._io, self._backend, self._scope = io, io.backend, io._scope
        s = self._session = io.backend.session
        self._user = s.user
        self._expiry = getattr(s, "expiry_time", None)
        self._sid = getattr(s, "session_id", None)
        self._refresh = _digest(getattr(s, "refresh_token", None))
        self._seen = {self._scope.credential}
        self._revoked = False
        self.session_id_changed = False
        self._block = None
        # Non-SDK adapters retain the original scope and cannot renew.
        if type(s) is tidalapi.Session:
            if (getattr(tidalapi, "__version__", None) != "0.8.11"
                    or type(s.request) is not Requests or s.request.session is not s
                    or "token_refresh" in vars(s) or not _session_id(self._sid)
                    or not isinstance(self._expiry, datetime)
                    or str(s.token_type).lower() != "bearer"):
                raise RuntimeError("unsupported SDK session")
            self._pool, self._request, self._config = s.request_session, s.request, s.config
            self._pkce = s.is_pkce
            self._block = self._deny_implicit
            s.token_refresh = self._block
        if not self.authorized():
            self.close()
            raise RuntimeError("session authorization changed")

    def _deny_implicit(self, refresh_token):
        # A catalogue request detected expiry. It cannot publish a credential
        # behind the worker's back, even while the worker is verifying a bearer.
        with self._lock:
            self._revoked = True
        return False

    def close(self):
        with self._lock:
            self._revoked = True
            if self._block is not None and vars(self._session).get("token_refresh") is self._block:
                del self._session.token_refresh

    def remaining_seconds(self):
        with self._lock:
            return _seconds(self._expiry) if self._block is not None else None

    def renew_after(self):
        """One wake just inside the existing fetch window, only for SDK refresh grants."""
        with self._lock:
            if self._block is None or not self._refresh:
                return None
            return max(0, _seconds(self._expiry) - _MARGIN + 1)

    def expiry_band(self):
        remaining = self.remaining_seconds()
        if remaining is None:
            return "unknown"
        if remaining <= 0:
            return "expired"
        if remaining < 3600:
            return "<1h"
        if remaining < 21600:
            return "1-6h"
        if remaining < 86400:
            return "6-24h"
        return ">=24h"

    def _matches(self):
        s = self._session
        if (self._io.backend is not self._backend or self._backend.session is not s
                or s.user is not self._user or self._io._scope != self._scope
                or not self._scope.shareable() or ResolutionScope.capture(self._backend) != self._scope
                or getattr(s, "session_id", None) != self._sid
                or getattr(s, "expiry_time", None) != self._expiry
                or _digest(getattr(s, "refresh_token", None)) != self._refresh):
            return False
        if self._block is None:
            return True
        return (getattr(self._backend, "user", self._user) is self._user
                and s.token_refresh is self._block and s.request_session is self._pool
                and s.request is self._request and s.request.session is s
                and s.config is self._config and s.is_pkce is self._pkce
                and s.config.api_oauth2_token == tidalapi.Config.api_oauth2_token
                and s.config.api_v1_location == tidalapi.Config.api_v1_location
                and str(s.token_type).lower() == "bearer" and _seconds(self._expiry) > 0)

    def authorized(self):
        with self._lock:
            if not self._revoked:
                try:
                    self._revoked = not self._matches()
                except Exception:
                    self._revoked = True
            return not self._revoked

    def accepts_resident(self, backend, audio):
        """Only the login that verified both credentials can carry completed audio."""
        grant = audio.grant
        with self._lock:
            return (backend is self._backend and self.authorized() and grant is not None
                    and not grant.revoked.is_set() and grant.scope.credential in self._seen
                    and self._scope.accepts_refresh(grant.scope)
                    and audio.account_id == self._scope.account
                    and audio.selection == (str(getattr(audio.track, "id", "")), self._scope.quality)
                    and getattr(audio.track, "allow_streaming", None) is not False)

    def _check(self, current):
        if not self.authorized():
            raise RuntimeError("session authorization changed")
        if not current():
            raise _Cancelled("selection retired")

    def renew_idle(self, current):
        """Only a superseding playback job may defer this attempt to its completion."""
        try:
            self.before_fetch(current)
        except _Cancelled:
            return False
        except RuntimeError:
            # The owner reconciles denial immediately and retains the original
            # deadline on a transport outage. Do not retry network failures.
            pass
        return True

    def before_fetch(self, current):
        with self._lock:
            self._check(current)
            if self._block is None or not self._refresh or _seconds(self._expiry) >= _MARGIN:
                return
        with self._backend._stream_resolution_lock:
            with self._lock:
                self._check(current)
                if _seconds(self._expiry) >= _MARGIN:  # Another fetch renewed first.
                    return
                s = self._session
                staged = _Staged(s)
                token = s.refresh_token
            try:
                if (_digest(token) != self._refresh
                        or type(s).token_refresh(staged, token) is not True):
                    raise ValueError
                self._check(current)
                credential = _digest(staged.access_token)
                if (not credential or credential in self._seen
                        or str(staged.token_type).lower() != "bearer"
                        or _seconds(staged.expiry_time) <= _MARGIN):
                    raise ValueError
                result = type(s.request)(staged).request("GET", "sessions")
                if result.status_code != 200:
                    raise ValueError
                identity = result.json()
                sid = identity["sessionId"]
                if (type(identity["userId"]) not in (int, str)
                        or str(identity["userId"]) != self._scope.account
                        or identity["countryCode"] != self._scope.market or not _session_id(sid)):
                    raise ValueError
                with self._lock:
                    self._check(current)
                    if _seconds(staged.expiry_time) <= _MARGIN:
                        raise ValueError
                    # The host is the sole SDK credential writer. Commit all
                    # fields together and derive the scope from the old login,
                    # never from an arbitrary new backend snapshot.
                    vars(s).update(access_token=staged.access_token, expiry_time=staged.expiry_time,
                                   token_type=staged.token_type, session_id=sid)
                    self.session_id_changed = sid != self._sid
                    self._sid, self._expiry = sid, staged.expiry_time
                    self._seen.add(credential)  # No reuse of any prior grant, including ABA.
                    self._io._scope = self._scope = replace(self._scope, credential=credential)
                    if not self.authorized():
                        raise ValueError
            except _Cancelled:
                raise
            except _Unavailable:
                # Reject this fetch, including its private staged token. A
                # still-current output retains exactly its original deadline.
                self._check(current)
                raise RuntimeError("session renewal unavailable") from None
            except Exception:
                with self._lock:
                    self._revoked = True
                raise RuntimeError("session renewal refused") from None
