"""Foreground access to the active host's TIDAL metadata. Never uses UI caches."""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from copy import copy
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from types import SimpleNamespace

import tidalapi

from backend.tidal import TidalBackend
from library_snapshot import Issue, Operation, Playlist, Snapshot, SyncError, valid_display_text


@dataclass(frozen=True)
class Receipt:
    """One SDK acknowledgement. Inheritance still needs independent readback."""

    ok: bool
    reason: str = ""
    uncertain: bool = False
    remote_uuid: str | None = None
    revision: str | None = None
    added: tuple[str, ...] = ()
    rejected: bool = False


class _Failure(Exception):
    """Only local, fixed reason codes may leave the SDK boundary."""


def _id(value):
    if type(value) in (int, str) and re.fullmatch("[1-9][0-9]{0,18}", str(value)):
        return str(value)
    return ""


def account_key(user_id):
    """Process-independent index for the host's already authenticated owner."""
    value = _id(user_id)
    return hashlib.sha256(f"tidal:user:{value}".encode()).hexdigest() if value else ""


def _uuid(value):
    return isinstance(value, str) and re.fullmatch("[a-zA-Z0-9_-]{1,128}", value)


def _revision(value):
    return value if isinstance(value, str) and value.strip() and "://" not in value else None


def _counts(data):
    counts = data.get("numberOfTracks"), data.get("numberOfVideos")
    if any(type(n) is not int or n < 0 for n in counts):
        raise _Failure("missing_count")
    return counts


def _track_count_matches(playlist, expected):
    return playlist.num_videos == 0 and (expected is None or playlist.num_tracks == expected)


def _owned(user_id, creator, kind):
    if kind in ("ARTIST", "EDITORIAL"):
        return False
    if kind == "USER" and _id(creator):
        return user_id == str(creator)
    return None


def _item_type(item, kind):
    # Album.type denotes release format. Artist.type may be the artist's role.
    subtype = str(item.get("type") or "").lower()
    if kind == "album" and subtype in ("ep", "single", "compilation"):
        return "album"
    if kind == "artist" and subtype.upper() in {role.value for role in tidalapi.Role}:
        return "artist"
    return subtype


def _blocked(item):
    return item.get("allowStreaming") is False or item.get("streamReady") is False


def _artwork(item, *keys, wide=False):
    for key in keys:
        value = item.get(key)
        if isinstance(value, dict):
            value = value.get("url")
        if image_id := TidalBackend.catalog_image_id(value, playlist_wide=wide):
            return image_id
    return ""


def _sort_date(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:[.][0-9]{1,9})?(?:Z|[+-][0-9]{2}:?[0-5][0-9]))?", value):
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return value


def _details(kind, item):
    """Only display metadata already present in this verified collection row."""
    if kind == "playlist":
        square = _artwork(item, "squareImage", "square_picture", "square_image", "image_url")
        wide = _artwork(item, "image", "picture", wide=True)
        return {key: value for key, value in (("cover_id", square), ("wide_id", wide)) if value}

    artist = item.get("artist")
    artist = artist if isinstance(artist, dict) else {}
    name, artist_id = artist.get("name"), _id(artist.get("id"))
    if isinstance(item.get("artists"), list):
        for credit in item["artists"]:
            if artist_id and valid_display_text(name):
                break
            if isinstance(credit, dict):
                artist_id = artist_id or _id(credit.get("id"))
                if not valid_display_text(name):
                    name = credit.get("name")
    labels = {"title": item.get("title") or item.get("name"), "artist": name}
    fields = {key: text[:512] for key, text in labels.items() if valid_display_text(text)}
    if kind == "track":
        album = item.get("album")
        album = album if isinstance(album, dict) else {}
        if album_id := _id(album.get("id")):
            fields["album_id"] = album_id
        if artist_id:
            fields["artist_id"] = artist_id
        duration = item.get("duration")
        if type(duration) is int and 0 < duration <= 2**31:
            fields["duration"] = duration
        cover = _artwork(album, "cover", "image", "squareImage", "imageId")
    else:
        cover = _artwork(item, "picture" if kind == "artist" else "cover")
    if cover:
        fields["cover_id"] = cover
    if kind in ("track", "album"):
        quality = item.get("audioQuality")
        if quality in ("LOSSLESS", "HIGH_LOSSLESS"):
            fields["quality"] = "CD"
        elif quality in ("HI_RES_LOSSLESS", "HI_RES", "MASTER"):
            fields["quality"] = "HI-RES"
        elif quality in ("HIGH", "HIGH_320", "LOW", "LOW_320K", "LOW_96K"):
            # Clear a previous badge. An omitted field in another occurrence
            # must leave this explicit result alone.
            fields["quality"] = None
    return fields


class _Requests(tidalapi.Requests):
    """Use the SDK's existing pool and request construction, including for writes.

    A private view prevents implicit token refresh. Only the host can renew.
    SDK request() logs URLs on errors, so use basic_request() and map status
    locally. Check even the SDK's own follow-up GETs after playlist mutations.
    """

    def __init__(self, session, gateway):
        super().__init__(session)
        self.gateway = gateway
        self.sent = False
        self.rejected = False
        self.playlist_read = None

    def _check(self):
        if not self.gateway.account() or self.session.access_token != self.gateway._session.access_token:
            raise _Failure("account_changed")

    def request(self, method, path, params=None, data=None, headers=None, base_url=None):
        self._check()
        metadata = method == "GET" and path.startswith("playlists/") and path.count("/") == 1
        if method != "GET":
            self.sent = True
        elif metadata:
            self.playlist_read = path.split("/")[1]
        try:
            response = self.basic_request(method, path, params, data, headers, base_url)
        finally:
            self._check()
        final = (200,) if method == "GET" else (200, 201, 204)
        if response.history or response.status_code not in final:
            # A denied metadata GET after a successful POST cannot undo that POST.
            if method != "GET" and not response.history and response.status_code in (401, 403, 412, 429):
                self.rejected = True
            raise _Failure({401: "unauthorized", 403: "unauthorized", 412: "playlist_changed",
                            429: "rate_limited"}.get(response.status_code, "request_failed"))
        if metadata:
            _counts(response.json())  # Check before the SDK coerces counts to int.
        return response


class _Read:
    """Keep v1 envelopes that the SDK's typed list methods discard."""

    def __init__(self, session, *, visible_tracks=False):
        self.visible_tracks = visible_tracks
        self.request = session.request.request
        self.user = session.user
        self.ends = {}
        self.issues = []
        self.revisions = {}
        self.display = {}
        self.sort_fields = {}

    def _sort(self, kind, item_id, row, item, owner=False):
        # The SDK uses the outer created as dateAdded. A followed playlist's
        # own creation time tells us nothing about when the user saved it.
        fields = {}
        added = row.get("created") if row is not item else None
        if kind == "playlist":
            if added is None and owner:
                added = item.get("createdAt") or item.get("created")
            if modified := _sort_date(item.get("lastUpdated")):
                fields["last_updated"] = modified
        elif kind == "album":
            if release := _sort_date(item.get("releaseDate")):
                fields["release_date"] = release
        elif kind == "track" and isinstance(item.get("album"), dict):
            title = item["album"].get("title")
            if valid_display_text(title) and len(title) <= 512:
                fields["album"] = title.strip()
        if date := _sort_date(added):
            fields["added_at"] = date
        if fields:
            self.sort_fields[kind, item_id] = fields

    def _verify_visible_tracks(self, path, limit, count, rows, etag):
        """Confirm the visible set for daily display without manufacturing a missing row."""
        def membership():
            values = self.request("GET", f"{self.user.favorites.base_url}/ids").json().get("TRACK")
            if not isinstance(values, list) or len(values) != count:
                raise _Failure("incomplete_page")
            ids = {_id(value) for value in values}
            if "" in ids or len(ids) != count:
                raise _Failure("incomplete_page")
            return ids

        visible = {_id(row.get("item", row).get("id")) for row in rows}
        if "" in visible or len(visible) != len(rows):
            raise _Failure("incomplete_page")
        ids = membership()
        missing = ids - visible
        if len(missing) != 1:
            raise _Failure("incomplete_page")
        again = self.request("GET", path, params={"limit": limit, "offset": 0})
        page = again.json()
        if (_revision(again.headers.get("etag")) != etag or page.get("offset") != 0
                or page.get("totalNumberOfItems") != count or page.get("items") != rows
                or membership() != ids):
            raise _Failure("revision_changed")
    def _page(self, key, path, limit, offset, total):
        reply = self.request("GET", path, params={"limit": limit, "offset": offset})
        page = reply.json()
        count = page["totalNumberOfItems"]
        rows = page["items"]
        etag = _revision(reply.headers.get("etag"))
        if (self.visible_tracks and key == "tracks" and offset == 0 and total is None and etag
                and type(count) is int and 1 < count <= limit and type(page["offset"]) is int
                and page["offset"] == 0 and isinstance(rows, list) and len(rows) == count - 1):
            self._verify_visible_tracks(path, limit, count, rows, etag)
            count = len(rows)
        if (type(count) is not int or count < 0 or total is not None and count != total
                or type(page["offset"]) is not int or page["offset"] != offset
                or not isinstance(rows, list) or len(rows) != min(limit, count - offset)):
            raise _Failure("incomplete_page")
        if (key.startswith("playlist:") and not etag
                or self.revisions.setdefault(key, etag) != etag):
            raise _Failure("revision_changed")
        return count, rows

    @staticmethod
    def _digest(rows):
        return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).digest()

    def pages(self, key, path, *, limit=100, total=None):
        offset, checks = 0, []
        while True:
            total, rows = self._page(key, path, limit, offset, total)
            if total > limit and not self.revisions[key]:
                checks.append((offset, self._digest(rows)))
            yield from rows
            offset += len(rows)
            if offset == total:
                break

        # A constant count cannot detect equal-size edits across offsets.
        # In the absence of a collection revision require one matching pass,
        # in reverse order, within this foreground read.
        for start, expected in reversed(checks):
            _, rows = self._page(key, path, limit, start, total)
            if self._digest(rows) != expected:
                raise _Failure("revision_changed")
        self.ends[key] = total

    def item(self, row, kind=None, key=None, position=None):
        # The /items wrapper carries the media type. Do not let a generic
        # parser silently turn an unknown type into a track or a video.
        row = row if isinstance(row, dict) else {}
        item = row.get("item", row)
        item = item if isinstance(item, dict) else {}
        item_id = _id(item.get("id"))
        outer = str(row.get("type") or "").lower() if "item" in row else ""
        inner = _item_type(item, kind)
        stated = outer or inner
        if not kind:
            kind = stated if stated in ("track", "video") else "unknown"
        if not item_id:
            reason = "missing_id"
        elif (kind not in ("track", "album", "artist")
              or any(media and media != kind for media in (outer, inner))):
            reason = "unsupported_type"
        elif kind != "artist" and _blocked(item):
            reason = "unavailable"
        elif kind != "artist" and not any(item.get(k) is True for k in ("allowStreaming", "streamReady")):
            reason = "availability_unknown"
        else:
            # Later playlist occurrences may omit fields from this same read.
            self.display.setdefault((kind, item_id), {}).update(_details(kind, item))
            if not key:
                self._sort(kind, item_id, row, item)
            return item_id
        self.issues.append(Issue(kind, item_id, reason, key, position, reason == "unavailable"))
        return "" if not key and reason == "unsupported_type" else item_id

    def favorites(self, name):
        path = f"{self.user.favorites.base_url}/{name}"
        ids = {}
        for row in self.pages(name, path):
            item = self.item(row, name[:-1])
            if item and item in ids:
                raise _Failure("repeated_favorite")
            if item:
                ids[item] = None
        return tuple(ids)

    def playlists(self):
        # Same endpoint as LoggedInUser.playlist_and_favorite_playlists.
        # get_playlists_count() counts only the root folder.
        path = f"users/{self.user.id}/playlistsAndFavoritePlaylists"
        seen = set()
        for row in self.pages("playlists", path, limit=50):
            data = row["playlist"]
            uuid = data["uuid"]
            if not _uuid(uuid) or uuid in seen or not isinstance(data["title"], str):
                raise _Failure("invalid_playlist")
            seen.add(uuid)
            if artwork := _details("playlist", data):
                self.display["playlist", uuid] = artwork
            owner = _owned(str(self.user.id), (data.get("creator") or {}).get("id"), data.get("type"))
            self._sort("playlist", uuid, row, data, owner)
            if owner is None:
                self.issues.append(Issue("playlist", uuid, "missing_creator", uuid))
            counts = _counts(data)
            key = f"playlist:{uuid}"
            rows = self.pages(key, f"playlists/{uuid}/items", total=sum(counts))
            first_issue = len(self.issues)
            tracks = [self.item(item, key=uuid, position=i) for i, item in enumerate(rows, 1)]
            videos = sum(i.kind == "video" for i in self.issues[first_issue:])
            if videos != counts[1]:
                self.issues.append(Issue("playlist", uuid, "video_count_changed", uuid))
            yield Playlist(uuid, data["title"], tracks, uuid, owner,
                           self.revisions[key], data.get("lastUpdated"))


class _ShelfRead(_Read):
    """Browse one category. Never supply a version or proof for a full snapshot."""

    def __init__(self, session):
        super().__init__(session)
        self.page = 0
        self.reported_total = None
        self.cause = ""
        self.checking_offset = None
        self.counts = {}

    def _gap(self, cause):
        self.cause = cause
        raise _Failure("incomplete_page")

    def _rows(self, response, key, offset, size, total):
        page = response.json()
        start, rows = page.get("offset"), page.get("items")
        if type(start) is not int or start != offset:
            self._gap("offset_mismatch")
        if not isinstance(rows, list) or len(rows) > size:
            self._gap("invalid_page")
        count = None
        if key in ("playlists", "playlist"):
            count = page.get("totalNumberOfItems")
            if type(count) is not int or count < 0:
                self._gap("invalid_total")
            if total is not None and count != total:
                self._gap("total_changed")
            if offset + len(rows) > count:
                self._gap("invalid_page")
            self.reported_total = count
        etag = _revision(response.headers.get("etag"))
        if self.revisions.setdefault(key, etag) != etag:
            raise _Failure("revision_changed")
        return count, rows

    def browse_pages(self, key, path, limit=100, total=None):
        def ids(rows):
            return tuple(_id(row.get("item", row).get("id")) for row in rows)

        favorite = key in ("tracks", "albums", "artists")
        offset, checks, first = 0, [], ()
        while True:
            self.page += 1
            if favorite and self.page > 1024:  # Bound a provider that never returns an end.
                self._gap("page_limit")
            for attempt, size in enumerate((limit, max(1, limit // 2))):
                try:
                    response = self.request("GET", path, params={"limit": size, "offset": offset})
                except _Failure as error:
                    if attempt or str(error) != "request_failed":
                        raise
                    continue
                total, rows = self._rows(response, key, offset, size, total)
                if favorite or rows or offset == total:
                    break
            # A short response may be a provider cap. Probe the next actual
            # offset until empty. Some small shelves repeat just the tail:
            # verify the original range before accepting that end marker.
            if favorite and not rows:
                break
            if first and len(rows) < len(first) and ids(rows) == first[-len(rows):]:
                reply = self.request("GET", path, params={"limit": limit, "offset": 0})
                _, again = self._rows(reply, key, 0, limit, None)
                if ids(again) != first:
                    self._gap("recheck_changed")
                break
            if not rows and offset < total:
                self._gap("empty_after_retry")
            if not self.revisions[key] and (favorite or offset or len(rows) < total):
                checks.append((self.page, offset, len(rows), self._digest(rows)))
            yield from rows
            first = ids(rows) if favorite and not offset and len(rows) < limit else ()
            offset += len(rows)
            if offset == total:
                break

        # A stable count alone cannot detect edits between pages. Recheck
        # the actual ranges, including provider caps smaller than our limit.
        if favorite and len(checks) <= 1:
            return
        for page, start, size, expected in reversed(checks):
            self.page, self.checking_offset = page, start
            reply = self.request("GET", path, params={"limit": size, "offset": start})
            _, rows = self._rows(reply, key, start, size, total)
            if len(rows) != size:
                self._gap("invalid_page")
            if self._digest(rows) != expected:
                raise _Failure("revision_changed")
            self.checking_offset = None

    def browse(self, shelf, directory):
        ids, playlists, tracks = {}, {}, []
        if shelf == "playlist":
            playlist, counts = directory
            key = playlist.key
            rows = self.browse_pages(shelf, f"playlists/{key}/items", total=sum(counts))
        elif shelf == "playlists":
            rows = self.browse_pages(shelf, f"users/{self.user.id}/playlistsAndFavoritePlaylists", 50)
        else:
            rows = self.browse_pages(shelf, f"{self.user.favorites.base_url}/{shelf}")

        reason = ""
        try:
            for row in rows:
                if shelf == "playlists":
                    data = row["playlist"]
                    uuid = data["uuid"]
                    if not _uuid(uuid) or uuid in playlists or not valid_display_text(data["title"]):
                        raise _Failure("invalid_playlist")
                    owner = _owned(str(self.user.id), (data.get("creator") or {}).get("id"), data.get("type"))
                    self.counts[uuid] = _counts(data)
                    playlists[uuid] = Playlist(uuid, data["title"], uuid=uuid, owned=owner)
                    self.display["playlist", uuid] = _details("playlist", data)
                    self._sort("playlist", uuid, row, data, owner)
                elif shelf == "playlist":
                    item = self.item(row, key=key, position=len(tracks) + 1)
                    if not item:
                        raise _Failure("missing_id")
                    tracks.append(item)
                else:
                    item = self.item(row, shelf[:-1])
                    if not item or item in ids:
                        self._gap("duplicate" if item else "invalid_item")
                    ids[item] = None
            if shelf == "playlist" and sum(i.kind == "video" for i in self.issues) != counts[1]:
                raise _Failure("revision_changed")
        except Exception as error:
            reason = str(error) if isinstance(error, _Failure) else "read_failed"
            # Discard the disputed page and all subsequent positions.
            if self.checking_offset is not None:
                end = self.checking_offset
                del tracks[end:]
                ids = dict.fromkeys(list(ids)[:end])
                playlists = dict(list(playlists.items())[:end])
                self.issues = [i for i in self.issues if (i.position <= end if i.position else i.id in ids)]
        if shelf == "playlist":
            playlists[key] = replace(playlist, tracks=tracks, revision=self.revisions.get(shelf))
        fields = {} if shelf in ("playlists", "playlist") else {shelf: tuple(ids)}
        return Snapshot(source="tidal", playlists=playlists.values(), issues=self.issues, **fields), reason


class Gateway:
    """Bind once per owner. guard() must check the captured host, backend,
    owner epoch and live authorization without starting another SDK request.
    Calls on an instance are serialized by the host library lock.
    """

    def __init__(self, backend, guard):
        self._backend, self._guard = backend, guard
        self._session = getattr(backend, "session", None)
        self._generation = getattr(backend, "_playback_generation", None)
        self._user = getattr(self._session, "user", None)
        self._id = _id(getattr(self._user, "id", None))
        self._market = getattr(self._session, "country_code", None)
        self._account = account_key(self._id)
        self.ends = {}
        self.display = {}
        self.sort_fields = {}
        self._version = ""

    def account(self) -> str:
        try:
            if (self._id and isinstance(self._user, tidalapi.LoggedInUser)
                    and self._guard() is True
                    and self._backend.session is self._session
                    and getattr(self._backend, "_playback_generation", None) is self._generation
                    and self._user.favorites.base_url == f"users/{self._id}/favorites"
                    and self._backend.user is self._session.user is self._user
                    and self._user.session is self._session and _id(self._user.id) == self._id
                    and self._session.country_code == self._market
                    and re.fullmatch("[A-Z]{2}", self._market)):
                return self._account
        except Exception:
            pass
        return ""

    @property
    def market(self) -> str:
        """A transfer may resume only in the same verified provider market."""
        return self._market if self.account() else ""

    def _view(self):
        if not self.account():
            raise _Failure("account_changed")
        view = copy(self._session)
        view.refresh_token = None
        view.request_session = SimpleNamespace(
            request=partial(self._session.request_session.request, allow_redirects=False))
        view.request = _Requests(view, self)
        view.user = tidalapi.LoggedInUser(view, self._user.id)
        return view

    def shelf(self, name, directory):
        self.sort_fields = {}
        try:
            read = _ShelfRead(self._view())
            result, reason = read.browse(name, directory)
            if not self.account() or reason in ("account_changed", "unauthorized"):
                raise _Failure(reason or "account_changed")
            self.sort_fields = read.sort_fields
            return result, read.display, read.counts, dict(
                reason=reason, page=read.page if reason else 0,
                reported_total=read.reported_total, cause=read.cause or reason)
        except _Failure as exc:
            raise SyncError(str(exc)) from None

    def daily_snapshot(self) -> Snapshot:
        """Only for a same-owner local refresh. Inheritance always uses strict snapshot()."""
        return self._snapshot(visible_tracks=True)

    def snapshot(self) -> Snapshot:
        return self._snapshot(visible_tracks=False)

    def _snapshot(self, *, visible_tracks) -> Snapshot:
        self.ends, self.display, self.sort_fields, self._version = {}, {}, {}, ""
        try:
            read = _Read(self._view(), visible_tracks=visible_tracks)
            ids = {name: read.favorites(name) for name in ("tracks", "albums", "artists")}
            playlists = tuple(read.playlists())
            result = Snapshot(source="tidal", complete=True, playlists=playlists,
                              issues=read.issues, market=self._market, **ids)
            revision = [self._account, self._market, result.content_hash, read.revisions,
                        sorted((p.uuid, p.modified_at) for p in playlists)]
            version = hashlib.sha256(json.dumps(revision, sort_keys=True).encode()).hexdigest()
            if not self.account():
                raise _Failure("account_changed")
            self.ends, self.display, self.sort_fields = read.ends, read.display, read.sort_fields
            if result.complete or all(i.unavailable for i in result.issues):
                self._version = version
            return replace(result, version=version)
        except Exception as error:
            reason = str(error) if isinstance(error, _Failure) else "read_failed"
            return Snapshot(source="tidal", issues=(Issue("snapshot", "remote", reason),))

    def unavailable(self, kind, item_id) -> bool | None:
        """True if blocked, False if playable, None when evidence is inconclusive."""
        if kind not in ("track", "album") or not _id(item_id):
            return None
        try:
            item = self._view().request.request("GET", f"{kind}s/{item_id}").json()
            if (_id(item.get("id")) != str(item_id) or _item_type(item, kind) not in ("", kind)
                    or not self.account()):
                return None
            if _blocked(item):
                return True
            if item.get("allowStreaming") is True or item.get("streamReady") is True:
                return False
        except Exception:
            pass
        return None

    def capabilities(self) -> dict:
        """Available SDK operations. Actual creator rights are checked per UUID."""
        user = self._user if self.account() else None
        favorites = getattr(user, "favorites", None)
        playlist = tidalapi.UserPlaylist
        methods = {f"{action}_{kind}": getattr(favorites, f"{action}_{kind}", None)
                   for action in ("add", "remove") for kind in ("track", "album", "artist")}
        methods.update(create=getattr(user, "create_playlist", None),
                       follow=getattr(favorites, "add_playlist", None),
                       unfollow=getattr(favorites, "remove_playlist", None))
        for action, name in (("delete", "delete"), ("rename", "edit"), ("append", "add"),
                             ("move", "move_by_indices"), ("remove_positions", "remove_by_indices")):
            methods[action] = getattr(playlist, name, None) if user else None
        supported = {name: callable(func) for name, func in methods.items()}
        params = inspect.signature(methods["append"]).parameters if supported["append"] else {}
        supported["append"] = supported["duplicates"] = "allow_duplicates" in params
        supported["insert"] = supported["append"] and "position" in params
        if supported["follow"]:
            supported["follow"] = "validate" in inspect.signature(methods["follow"]).parameters
        return supported

    def apply(self, op: Operation, *, check_title=False) -> Receipt:
        """Send at most one mutation. A failed acknowledgement is never retried."""
        view = None
        try:
            view = self._view()
            if op.target != "remote" or op.expected_version not in ("", self._version):
                raise _Failure("stale_operation")
            caps = self.capabilities()
            if op.kind == "playlist":
                receipt = self._playlist(view, op, caps, check_title=check_title)
            else:
                method = f"{op.action}_{op.kind}"
                if op.kind not in ("track", "album", "artist") or not _id(op.id) or not caps.get(method):
                    raise _Failure("unsupported_operation")
                receipt = Receipt(getattr(view.user.favorites, method)(op.id) is True)
            view.request._check()
            if not receipt.ok:
                return replace(receipt, reason="unconfirmed", uncertain=True)
            return receipt
        except Exception as error:
            reason = str(error) if isinstance(error, _Failure) else "request_failed"
            rejected = bool(view and view.request.rejected)
            return Receipt(False, reason, uncertain=bool(view and view.request.sent and not rejected),
                           rejected=rejected)
        finally:
            if view and view.request.sent:
                # Even an interrupted response may have changed the collection.
                self._version = ""

    def _playlist(self, view, op, caps, *, check_title=False):
        desired, uuid = op.playlist, op.remote_uuid
        if not desired or desired.key != op.id or type(desired.owned) is not bool:
            raise _Failure("invalid_playlist")
        action = op.action
        if action == "add":
            action = "create" if desired.owned else "follow"
        if action == "remove":
            action = "delete" if desired.owned else "unfollow"
        if action == "edit" and op.positions:
            action = "insert"
        if action not in ("create", "follow", "unfollow", "delete", "rename", "append",
                          "insert", "remove_positions", "move") or not caps[action]:
            raise _Failure("unsupported_operation")
        if action in ("append", "insert") and type(op.dedupe) is not bool:
            raise _Failure("unsupported_operation")
        if action in ("create", "rename") and not desired.name.strip():
            raise _Failure("missing_name")
        if action == "create":
            if uuid or not desired.owned:
                raise _Failure("invalid_playlist")
            created = view.user.create_playlist(desired.name, "")
            if (not isinstance(created, tidalapi.UserPlaylist) or not _uuid(created.id)
                    or created.id != view.request.playlist_read or not _revision(created._etag)
                    or not _track_count_matches(created, 0)
                    or _owned(self._id, getattr(created.creator, "id", None), created.type) is not True):
                raise _Failure("unconfirmed")
            return Receipt(True, remote_uuid=created.id, revision=created._etag)
        if (not _uuid(uuid) or desired.uuid != uuid
                or desired.owned != (action not in ("follow", "unfollow"))):
            raise _Failure("invalid_playlist")
        # Session.playlist(uuid).factory() would fetch owned metadata twice.
        current = tidalapi.UserPlaylist(view, uuid)
        owner = _owned(self._id, getattr(current.creator, "id", None), current.type)
        if current.id != uuid or owner is not desired.owned:
            raise _Failure("ownership_changed")
        if action == "follow":
            return Receipt(view.user.favorites.add_playlist(uuid, validate=True) is True,
                           remote_uuid=uuid)
        if (not _revision(op.expected_revision) or op.expected_revision != current._etag
                or check_title and current.name != desired.name
                or not _track_count_matches(current, op.expected_tracks)):
            raise _Failure("playlist_changed")
        if action == "unfollow":
            return Receipt(view.user.favorites.remove_playlist(uuid) is True, remote_uuid=uuid)
        if action == "delete":
            return Receipt(current.delete() is True, remote_uuid=uuid)
        if action == "rename":
            return Receipt(current.edit(title=desired.name) is True, remote_uuid=uuid)
        count = current.num_tracks
        receipt = self._items(current, action, op)
        if not receipt.ok:
            return replace(receipt, remote_uuid=None, revision=None)
        count += -len(op.positions) if action == "remove_positions" else len(receipt.added)
        # UserPlaylist._reparse() mutates the same object after writing.
        # Never promote its UUID or revision without checking the new fields.
        if (current.id != uuid or not _revision(current._etag) or current._etag == op.expected_revision
                or not _track_count_matches(current, count)
                or _owned(self._id, getattr(current.creator, "id", None), current.type) is not True):
            raise _Failure("playlist_changed")
        return receipt

    @staticmethod
    def _items(current, action, op):
        n = current.num_tracks
        positions = op.positions
        if (len(positions) > 100
                or any(type(i) is not int or i < 1 for i in positions)
                or tuple(sorted(set(positions))) != positions):
            raise _Failure("invalid_positions")
        if action in ("append", "insert"):
            if action == "insert" and not positions:
                raise _Failure("invalid_positions")
            start = n if action == "append" else positions[0] - 1
            if (not 0 <= start <= n or positions and
                    positions != tuple(range(start + 1, start + 1 + len(positions)))):
                raise _Failure("invalid_positions")
            tracks = op.playlist.tracks
            if positions:
                if positions[-1] > len(tracks):
                    raise _Failure("invalid_positions")
                tracks = tracks[start:positions[-1]]
            if not 1 <= len(tracks) <= 100 or not all(map(_id, tracks)):
                raise _Failure("invalid_batch")
            batch = list(dict.fromkeys(tracks)) if op.dedupe else list(tracks)
            options = {"position": start} if action == "insert" else {}
            added = current.add(batch, allow_duplicates=not op.dedupe, **options)
            if not isinstance(added, list) or not all(map(_id, added)):
                raise _Failure("unconfirmed")
            actual = tuple(map(str, added))
            return Receipt(actual == tuple(batch), remote_uuid=current.id,
                           revision=current._etag, added=actual)
        if not positions or positions[-1] > n:
            raise _Failure("invalid_positions")
        indices = [i - 1 for i in positions]
        if action == "move":
            if type(op.to_position) is not int or not 1 <= op.to_position <= n:
                raise _Failure("invalid_positions")
            ok = current.move_by_indices(indices, op.to_position - 1)
        else:
            ok = current.remove_by_indices(indices)
        return Receipt(ok is True, remote_uuid=current.id, revision=current._etag)
